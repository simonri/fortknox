"""/storage/{path}: same-origin proxy for signed storage URLs (port of src/app/api/storage/[...path]/route.ts).

Why: agent sandboxes (Claude Desktop's code execution among them) only let traffic out to the host the MCP server
runs on. Signed storage URLs point at the storage host, so the MCP model-free upload (PUT bytes to upload_url) and
signed document downloads were blocked inside such sandboxes. The MCP tools hand out URLs under this route instead,
and this handler forwards them to storage unchanged.

What the browser is told about the bytes is NOT taken from storage. The object's Content-Type and
Content-Disposition are whatever the uploader declared on PUT, and the proxy serves anonymous visitors on our
origin: relaying them would let an HTML or SVG upload run scripts with our origin's authority. Downloads are
therefore served as opaque attachments (application/octet-stream + the opaque document CSP) unless the object is a
document whose DB-validated mime type is natively inline-safe (PDF, raster images), in which case that type is
served.

Auth: deliberately none. The caller is a sandbox with no session, and the signed storage token is the credential:
storage validates it against the exact object path on every request. The proxy only forwards signed object paths on
the documents bucket, only to our own storage origin, with a token present; it never mints, reads or relays any key.

The token arrives in the Authorization header, never in the URL (CASA 2.1.1: no credential in a URL this application
serves, where it would reach access logs, browser history and Referer headers). A request with `token` in its query
string is refused before anything is forwarded. The proxy's own request to storage carries the token in the query
because that is the only place storage reads it; that hop is server to server and the URL is never logged or
returned.

  GET/HEAD  /storage/sign/documents/<key>[?download[=name]]  download
  PUT       /storage/upload/sign/documents/<key>             upload
  each with  Authorization: Bearer <signed token>
"""

import math
from collections.abc import AsyncIterator
from typing import Literal

import httpx
import structlog
from api.bookkeeping.service import (
  document_key_from_proxy_path,
  inline_safe_mime_type,
  opaque_document_csp,
  read_body_with_cap,
  resolve_upstream_storage_url_with_token,
  storage_token_from_authorization,
)
from api.common.content_disposition import content_disposition, decode_uri_component
from api.common.errors import error_response_from_code
from api.common.js_error import error_message, error_name
from api.common.js_json import js_to_number
from api.common.logger import create_logger
from api.logging import Logger
from api.postgres import DBSession
from api.storage.repository import DocumentRow, find_document_by_storage_path
from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse

router = APIRouter(tags=["storage"])

log = create_logger("api/storage-proxy")
# error_response_from_code logs the error envelope through structlog (its own convention), under the same name.
errors_log: Logger = structlog.get_logger("api/storage-proxy")

# The route's own path: src/app/api/storage/[...path] minus `/api`. lib/core/documents/storage-proxy.ts
# STORAGE_PROXY_ROUTE (bookkeeping's, the prefix it rewrites signed URLs onto) must name this same path.
ROUTE = "/storage"

# Above every caller's own cap (MCP upload 10 MB, document max 10 MB).
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
UPSTREAM_TIMEOUT_SECONDS = 60

REQUEST_HEADERS_FORWARDED = ("content-type", "cache-control", "x-upsert", "range", "if-none-match", "if-modified-since")

# Deliberately without content-type and content-disposition: both are uploader-declared object metadata. And without
# cache-control: see BASE_HEADERS.
RESPONSE_HEADERS_FORWARDED = ("content-length", "content-range", "accept-ranges", "etag", "last-modified")

# The sandbox fetch is not a browser, but a browser-based MCP client would need these and they cost nothing: the
# token still gates every request. Any origin, and never with credentials: the Authorization header a script sets
# itself is the credential, a cookie is not, so no Access-Control-Allow-Credentials. Authorization is not a
# safelisted request header and must be named here for the preflight to pass.
CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, PUT, OPTIONS",
  "Access-Control-Allow-Headers": "Authorization, Content-Type, Cache-Control, x-upsert, Range",
  "Access-Control-Max-Age": "600",
}

# On every answer, refusals included. nosniff: a served document is never sniffed into something executable.
# no-referrer: nothing that opens from a served document learns the address it was served from. no-store, never
# storage's own Cache-Control: the URL no longer holds the token, so a cache keyed on the URL that kept a document
# would hand it to a request that carries no token at all.
BASE_HEADERS = {
  **CORS_HEADERS,
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Cache-Control": "private, no-store",
  "Vary": "Authorization",
}

# Every refusal of the path and token resolution, by its reason.
REJECTION_CODES = {
  "unsupported_path": "STORAGE_PROXY_UNSUPPORTED_PATH",
  "missing_token": "STORAGE_PROXY_TOKEN_REQUIRED",
  "token_in_url": "STORAGE_PROXY_TOKEN_IN_URL",
  "api_key_as_token": "STORAGE_PROXY_API_KEY_REFUSED",
  "storage_unconfigured": "STORAGE_PROXY_UNCONFIGURED",
}

type Method = Literal["GET", "HEAD", "PUT"]


def upstream_client() -> httpx.AsyncClient:
  """The client upstream requests go through (tests swap in an httpx.MockTransport). No redirects followed."""
  return httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_SECONDS, follow_redirects=False)


def _with_base_headers[R: Response](response: R) -> R:
  for key, value in BASE_HEADERS.items():
    response.headers[key] = value
  return response


def _object_path_of(request: Request) -> str:
  """Everything after `/storage/`, still percent-encoded as received."""
  raw = request.scope.get("raw_path")
  pathname = raw.decode("latin-1") if raw else request.url.path
  prefix = f"{ROUTE}/"
  return pathname[len(prefix) :] if pathname.startswith(prefix) else ""


async def _lookup_served_document(session: DBSession, object_path: str) -> tuple[str | None, str | None]:
  """(inline-safe mime type, file name) of the document row behind a proxied download key. Runs only after storage
  accepted the signed token. Every failure (no row, DB error, unsafe type) falls back to the opaque default rather
  than trusting anything else."""
  key = document_key_from_proxy_path(object_path)
  if not key:
    return None, None
  try:
    try:
      async with session.begin_nested():
        row: DocumentRow | None = await find_document_by_storage_path(session, key)
    except SQLAlchemyError as e:
      # The query itself errored (the TS's `{ error }` from Supabase).
      log.warn("storage proxy document lookup failed", {"message": str(e)})
      return None, None
    if row is None:
      return None, None
    return inline_safe_mime_type(row.mime_type), row.file_name
  except Exception as e:
    log.warn("storage proxy document lookup threw", {"message": str(e)})
    return None, None


def _file_name_from_object_path(object_path: str) -> str:
  """Last segment of the object key, decoded, as the filename of last resort. A malformed escape anywhere makes
  decodeURIComponent throw, and the raw segment is used whole."""
  last = object_path.split("/")[-1]
  try:
    return decode_uri_component(last) or "download"
  except ValueError:
    return last or "download"


async def _served_content_headers(session: DBSession, object_path: str, query: list[tuple[str, str]], upstream_ok: bool) -> dict[str, str]:
  """Content-Type / Content-Disposition / CSP for a GET or HEAD from what the database says about the object, never
  from storage's echo of the uploader's metadata. Storage's own `?download[=name]` convention is honoured for the
  disposition and filename."""
  mime_type, file_name = await _lookup_served_document(session, object_path) if upstream_ok else (None, None)
  download = next((value for name, value in query if name == "download"), None)
  name = download or file_name or _file_name_from_object_path(object_path)
  if mime_type:
    return {"Content-Type": mime_type, "Content-Disposition": content_disposition("inline" if download is None else "attachment", name)}
  return {
    "Content-Type": "application/octet-stream",
    "Content-Disposition": content_disposition("attachment", name),
    "Content-Security-Policy": opaque_document_csp(),
  }


def _without_token(error: BaseException, token: str | None) -> Exception:
  """The upstream failure as it may be logged. An error from the request can quote the URL it was asked for, and that
  URL holds the token: the copy carries the name and the message with the token cut out, and neither the original
  traceback nor its cause or context (a fresh, never raised exception)."""
  message = error_message(error)
  safe = Exception(message.replace(token, "[token]") if token else message)
  safe.name = error_name(error)  # type: ignore[attr-defined]
  return safe


def _rejected(reason: str | None) -> Response:
  # A resolution always names its reason when it refuses; UNCONFIGURED is the fail-closed answer otherwise.
  code = REJECTION_CODES.get(reason or "", "STORAGE_PROXY_UNCONFIGURED")
  return _with_base_headers(error_response_from_code(code, errors_log))


async def _proxy(request: Request, session: DBSession, method: Method) -> Response:
  object_path = _object_path_of(request)
  query = list(request.query_params.multi_items())
  token = storage_token_from_authorization(request.headers.get("authorization"))
  resolved = resolve_upstream_storage_url_with_token(object_path, query, token)
  if not resolved.ok or not resolved.url:
    return _rejected(resolved.reason)

  headers = {name: value for name in REQUEST_HEADERS_FORWARDED if (value := request.headers.get(name))}

  body: bytes | None = None
  if method == "PUT":
    declared = js_to_number(request.headers.get("content-length", "0"))
    if math.isfinite(declared) and declared > MAX_UPLOAD_BYTES:
      return _with_base_headers(error_response_from_code("STORAGE_PROXY_BODY_TOO_LARGE", errors_log))
    # Stream with a cap: the declared length is advisory (absent or wrong), and the token is only validated upstream,
    # so never buffer an unbounded body before measuring it.
    body = await read_body_with_cap(request.stream(), MAX_UPLOAD_BYTES)
    if body is None:
      return _with_base_headers(error_response_from_code("STORAGE_PROXY_BODY_TOO_LARGE", errors_log))
    headers.setdefault("content-type", "application/octet-stream")

  client = upstream_client()
  try:
    upstream = await client.send(client.build_request(method, resolved.url, headers=headers, content=body), stream=True)
  except Exception as e:  # fetch() rejecting for any reason (bad URL included) is STORAGE_PROXY_UPSTREAM_UNAVAILABLE
    await client.aclose()
    log.error("storage proxy upstream request failed", _without_token(e, token), {"method": method})  # noqa: TRY400 (create_logger, not logging)
    return _with_base_headers(error_response_from_code("STORAGE_PROXY_UPSTREAM_UNAVAILABLE", errors_log))

  response_headers = dict(BASE_HEADERS)
  for name in RESPONSE_HEADERS_FORWARDED:
    if value := upstream.headers.get(name):
      response_headers[name] = value

  if method == "PUT":
    # Storage answers an upload with its own small JSON envelope, not object bytes, so its type is safe to relay.
    if upstream_type := upstream.headers.get("content-type"):
      response_headers["Content-Type"] = upstream_type
  else:
    response_headers.update(await _served_content_headers(session, object_path, query, upstream.is_success))

  async def close() -> None:
    await upstream.aclose()
    await client.aclose()

  if method == "HEAD":
    await close()
    response = Response(status_code=upstream.status_code, headers=response_headers)
    if "content-length" in response_headers:
      response.headers["content-length"] = response_headers["content-length"]
    return response

  async def chunks() -> AsyncIterator[bytes]:
    async for chunk in upstream.aiter_bytes():
      yield chunk

  return StreamingResponse(chunks(), status_code=upstream.status_code, headers=response_headers, background=BackgroundTask(close))


@router.get(f"{ROUTE}/{{path:path}}", include_in_schema=False)
async def storage_get(request: Request, session: DBSession, path: str) -> Response:
  return await _proxy(request, session, "GET")


@router.head(f"{ROUTE}/{{path:path}}", include_in_schema=False)
async def storage_head(request: Request, session: DBSession, path: str) -> Response:
  return await _proxy(request, session, "HEAD")


@router.put(f"{ROUTE}/{{path:path}}", include_in_schema=False)
async def storage_put(request: Request, session: DBSession, path: str) -> Response:
  return await _proxy(request, session, "PUT")


@router.options(f"{ROUTE}/{{path:path}}", include_in_schema=False)
async def storage_options(path: str) -> Response:
  return Response(status_code=204, headers=CORS_HEADERS)
