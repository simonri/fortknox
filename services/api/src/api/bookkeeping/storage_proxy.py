"""Same-origin proxy for signed documents-bucket URLs (port of src/lib/core/documents/storage-proxy.ts).

Agent sandboxes only allow network egress to the host the MCP server lives on. These helpers rewrite a signed URL
onto the API's own `/storage/...` route and resolve it back to the upstream signed URL inside the proxy route
(api/storage/endpoints.py). The signed token is the only credential on both sides: the proxy grants nothing the storage
host did not already grant, and it refuses every path that is not a signed object path on the documents bucket. The
token never rides in the proxy URL (CASA 2.1.1): the rewrite moves it into an `Authorization: Bearer` header the caller
sends, and the proxy refuses a request that still carries `token` in its query. Only the proxy's own server-to-server
request puts it back in the query, because that is storage's contract. Without a public URL the rewrite is a no-op.

Fortknox: Accounted's upstream was NEXT_PUBLIC_SUPABASE_URL, the Supabase Storage host. Fortknox signs documents-bucket
URLs itself in Supabase's shape on the API origin (RULINGS 7: the Supabase URL becomes FORTKNOX_API_BASE_URL;
api/bookkeeping/documents_bucket.py mints them, storage_object_endpoints.py serves them), so the upstream origin is
settings.API_BASE_URL. The proxy route is served by the API too, so the "app URL" of the rewrite is also the API's
public URL, where Accounted used NEXT_PUBLIC_APP_URL (the Next app served /api/storage).
"""

import re
from collections.abc import AsyncIterable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qsl, quote_plus

from api.common.content_disposition import decode_uri_component
from api.common.whatwg_url import url_origin, url_pathname, url_search
from api.settings import settings

# The route's path: src/app/api/storage/[...path] minus `/api` (api/storage/endpoints.py ROUTE).
STORAGE_PROXY_ROUTE = "/storage"

# Content types a browser renders natively without a script context: PDF and the raster image formats the archive
# accepts. Everything else that can reach the archive (HTML mail bodies, XHTML iXBRL, Peppol XML, SVG, JSON, unknown
# or legacy types) is active content on our origin and is served under OPAQUE_DOCUMENT_CSP.
INLINE_SAFE_MIME_TYPES: frozenset[str] = frozenset({"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif"})

# Policy for every served document that is not natively inline-safe: `sandbox` makes it opaque-origin and
# script-free, the source directives block outbound requests (a tracking pixel in a mail body), inline styles and
# data:/blob: images keep working.
OPAQUE_DOCUMENT_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data: blob:"


def opaque_document_csp() -> str:
  """OPAQUE_DOCUMENT_CSP (a function so the platform route's tests can stand it in)."""
  return OPAQUE_DOCUMENT_CSP


def _js_lower(value: str) -> str:
  return value.lower()


# String.prototype.trim's whitespace.
_JS_WS = " \t\n\v\f\r                 　﻿"


def inline_safe_mime_type(mime_type: str | None) -> str | None:
  """Canonical (lower-case, parameter-free) form of `mime_type` when it is inline-safe, else None. Legacy rows hold
  client-declared strings, so parameters and case are tolerated on the way in but never echoed back out."""
  if not mime_type:
    return None
  essence = _js_lower(mime_type.split(";")[0].strip(_JS_WS))
  return essence if essence in INLINE_SAFE_MIME_TYPES else None


def document_key_from_proxy_path(object_path: str) -> str | None:
  """The documents-bucket object key behind a proxied download path (`sign/documents/<key>`, still percent-encoded),
  decoded so it can be matched against document_attachments.storage_path. None for upload paths and anything else."""
  prefix = "sign/documents/"
  if not object_path.startswith(prefix):
    return None
  try:
    return decode_uri_component(object_path[len(prefix) :])
  except ValueError:
    return None


# Upstream prefix under the storage API that every signed object URL shares.
UPSTREAM_OBJECT_PREFIX = "/storage/v1/object/"

# Only token-authenticated object paths on the documents bucket: signed downloads and signed uploads.
_ALLOWED_OBJECT_PATH = re.compile(r"^(sign|upload/sign)/documents/[^/]+")


def is_allowed_object_path(object_path: str) -> bool:
  return _ALLOWED_OBJECT_PATH.match(object_path) is not None


@dataclass(frozen=True, slots=True)
class StorageProxyResolution:
  ok: bool
  url: str | None = None
  reason: Literal["unsupported_path", "missing_token", "token_in_url", "api_key_as_token", "storage_unconfigured"] | None = None


def has_only_plain_segments(object_path: str) -> bool:
  """Every segment of the (still percent-encoded) path is a plain name: no empty segment, no `.`/`..` in raw or
  percent-encoded form (the WHATWG URL parser normalises those away), no backslash, no encoded slash, no malformed
  escape."""
  for segment in object_path.split("/"):
    if segment == "":
      return False
    try:
      decoded = decode_uri_component(segment)
    except ValueError:
      return False
    if decoded in (".", ".."):
      return False
    if "\\" in decoded or "/" in decoded:
      return False
  return True


def _trim_trailing_slash(value: str) -> str:
  return re.sub(r"/+\Z", "", value)


def upstream_storage_origin() -> str | None:
  """The origin signed documents-bucket URLs live on (Accounted's NEXT_PUBLIC_SUPABASE_URL; Fortknox's API_BASE_URL),
  None when unset or unparseable."""
  raw = (settings.API_BASE_URL or "").strip(_JS_WS)
  if not raw:
    return None
  origin = url_origin(raw)
  return origin


# Name of the query parameter storage's own signed URLs carry the token in.
TOKEN_PARAM = "token"

# Prefix of every credential Fortknox issues (API keys gnubok_sk_, MCP refresh tokens gnubok_rt_). MCP clients send those
# to this same host in the same header, so one that lands here by mistake is refused, never relayed inside a URL.
APP_CREDENTIAL_PREFIX = "gnubok_"


def storage_token_from_authorization(header: str | None) -> str | None:
  """The signed storage token from an `Authorization: Bearer <token>` header, None when it is absent or not a Bearer."""
  match = re.fullmatch(r"Bearer +(\S+)", (header or "").strip(_JS_WS), re.IGNORECASE)
  return match.group(1) if match else None


def _query_key(pair: str) -> str:
  """The decoded name of one raw `name=value` query pair; a malformed escape cannot spell `token`, so it is compared
  as written."""
  raw = pair.split("=")[0].replace("+", " ")
  try:
    return decode_uri_component(raw)
  except ValueError:
    return raw


def to_same_origin_storage_request(signed_url: str, app_base_url: str | None = None) -> dict[str, Any]:
  """Rewrite a signed documents-bucket URL onto the proxy route as the `{url, headers}` a client requests: the proxy
  URL without the token, the token in an `Authorization: Bearer` header, every other query parameter as storage encoded
  it. The input unchanged, with no headers, when it is not a signed documents-bucket URL on our storage host or when
  no public URL is configured."""
  unchanged = {"url": signed_url, "headers": {}}
  base = (settings.API_BASE_URL if app_base_url is None else app_base_url).strip(_JS_WS)
  upstream = upstream_storage_origin()
  if not base or not upstream:
    return unchanged
  origin = url_origin(signed_url)
  pathname = url_pathname(signed_url)
  search = url_search(signed_url)
  if origin is None or pathname is None or search is None:
    return unchanged
  if origin != upstream or not pathname.startswith(UPSTREAM_OBJECT_PREFIX):
    return unchanged
  # Keep the pathname exactly as storage encoded it: the token was signed over the real key.
  object_path = pathname[len(UPSTREAM_OBJECT_PREFIX) :]
  if not is_allowed_object_path(object_path):
    return unchanged
  token = next((value for key, value in parse_qsl(search[1:], keep_blank_values=True) if key == TOKEN_PARAM), None)
  if not token:
    return unchanged
  rest = "&".join(pair for pair in search[1:].split("&") if pair != "" and _query_key(pair) != TOKEN_PARAM)
  return {
    "url": f"{_trim_trailing_slash(base)}{STORAGE_PROXY_ROUTE}/{object_path}{f'?{rest}' if rest else ''}",
    "headers": {"Authorization": f"Bearer {token}"},
  }


def _form_encode(value: str) -> str:
  """application/x-www-form-urlencoded as URLSearchParams serializes it: alphanumerics and `*-._` kept, space as
  `+`, everything else percent-encoded from UTF-8 (lone surrogates as U+FFFD)."""
  return quote_plus(value.encode("utf-8", "replace"), safe="*").replace("~", "%7E")


def search_params_to_string(query: list[tuple[str, str]]) -> str:
  """URLSearchParams.toString() over decoded (name, value) pairs."""
  return "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in query)


def resolve_upstream_storage_url(object_path: str, query: list[tuple[str, str]], token: str | None) -> StorageProxyResolution:
  """The upstream signed URL for a proxied path (everything after `/storage/`, still percent-encoded), its query and
  the token from the request's Authorization header. Fails closed on anything outside the signed documents-bucket
  paths, on a token sent in the query string, and on one of Fortknox's own credentials sent as the token."""
  upstream = upstream_storage_origin()
  if not upstream:
    return StorageProxyResolution(ok=False, reason="storage_unconfigured")
  if not is_allowed_object_path(object_path) or not has_only_plain_segments(object_path):
    return StorageProxyResolution(ok=False, reason="unsupported_path")
  if any(key == TOKEN_PARAM for key, _ in query):
    return StorageProxyResolution(ok=False, reason="token_in_url")
  if not token:
    return StorageProxyResolution(ok=False, reason="missing_token")
  if token.startswith(APP_CREDENTIAL_PREFIX):
    return StorageProxyResolution(ok=False, reason="api_key_as_token")
  # Storage reads the token from the query string and nowhere else. The proxy requests this URL itself, server to
  # server; it is never logged or sent back to the client.
  url = f"{upstream}{UPSTREAM_OBJECT_PREFIX}{object_path}?{search_params_to_string([(TOKEN_PARAM, token), *query])}"
  # Belt and braces: whatever the request actually asks for, after URL normalisation, must sit inside the allowlist.
  normalised = url_pathname(url)
  if normalised is None:
    return StorageProxyResolution(ok=False, reason="unsupported_path")
  if not normalised.startswith(UPSTREAM_OBJECT_PREFIX) or not is_allowed_object_path(normalised[len(UPSTREAM_OBJECT_PREFIX) :]):
    return StorageProxyResolution(ok=False, reason="unsupported_path")
  return StorageProxyResolution(ok=True, url=url)


async def read_body_with_cap(chunks: AsyncIterable[bytes] | None, max_bytes: int) -> bytes | None:
  """Read a body into memory, stopping as soon as it exceeds `max_bytes` instead of buffering an unbounded payload
  first (the proxy is unauthenticated until storage checks the token). None when the cap is exceeded."""
  if chunks is None:
    return b""
  out = bytearray()
  iterator = chunks.__aiter__()
  try:
    async for chunk in iterator:
      if not chunk:
        continue
      out += chunk
      if len(out) > max_bytes:
        return None
  finally:
    close = getattr(iterator, "aclose", None)
    if close is not None:
      try:
        await close()
      except Exception:
        pass
  return bytes(out)
