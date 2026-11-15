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

Auth: deliberately none. The caller is a sandbox with no session, and the signed token in the query string is the
credential: storage validates it against the exact object path on every request. The proxy only forwards signed
object paths on the documents bucket, only to our own storage origin, with a token present; it never mints, reads or
relays any key.

  GET/HEAD  /storage/sign/documents/<key>?token=...         download
  PUT       /storage/upload/sign/documents/<key>?token=...  upload
"""

import math
from collections.abc import AsyncIterator
from typing import Literal

import httpx
import structlog
from api.bookkeeping.service import document_key_from_proxy_path, inline_safe_mime_type, opaque_document_csp, read_body_with_cap, resolve_upstream_storage_url
from api.common.content_disposition import content_disposition, decode_uri_component
from api.common.errors import error_response_from_code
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

# Deliberately without content-type and content-disposition: both are uploader-declared object metadata.
RESPONSE_HEADERS_FORWARDED = ("content-length", "content-range", "accept-ranges", "cache-control", "etag", "last-modified")

# The sandbox fetch is not a browser, but a browser-based MCP client would need these and they cost nothing: the
# token still gates every request.
CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, HEAD, PUT, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Cache-Control, x-upsert, Range",
  "Access-Control-Max-Age": "600",
}

type Method = Literal["GET", "HEAD", "PUT"]


def upstream_client() -> httpx.AsyncClient:
  """The client upstream requests go through (tests swap in an httpx.MockTransport). No redirects followed."""
  return httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_SECONDS, follow_redirects=False)


def _with_cors[R: Response](response: R) -> R:
  for key, value in CORS_HEADERS.items():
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


def _rejected(reason: str | None) -> Response:
  if reason == "unsupported_path":
    code = "STORAGE_PROXY_UNSUPPORTED_PATH"
  elif reason == "missing_token":
    code = "STORAGE_PROXY_TOKEN_REQUIRED"
  else:
    code = "STORAGE_PROXY_UNCONFIGURED"
  return _with_cors(error_response_from_code(code, errors_log))


async def _proxy(request: Request, session: DBSession, method: Method) -> Response:
  object_path = _object_path_of(request)
  query = list(request.query_params.multi_items())
  resolved = resolve_upstream_storage_url(object_path, query)
  if not resolved.ok or not resolved.url:
    return _rejected(resolved.reason)

  headers = {name: value for name in REQUEST_HEADERS_FORWARDED if (value := request.headers.get(name))}

  body: bytes | None = None
  if method == "PUT":
    declared = js_to_number(request.headers.get("content-length", "0"))
    if math.isfinite(declared) and declared > MAX_UPLOAD_BYTES:
      return _with_cors(error_response_from_code("STORAGE_PROXY_BODY_TOO_LARGE", errors_log))
    # Stream with a cap: the declared length is advisory (absent or wrong), and the token is only validated upstream,
    # so never buffer an unbounded body before measuring it.
    body = await read_body_with_cap(request.stream(), MAX_UPLOAD_BYTES)
    if body is None:
      return _with_cors(error_response_from_code("STORAGE_PROXY_BODY_TOO_LARGE", errors_log))
    headers.setdefault("content-type", "application/octet-stream")

  client = upstream_client()
  try:
    upstream = await client.send(client.build_request(method, resolved.url, headers=headers, content=body), stream=True)
  except Exception as e:  # fetch() rejecting for any reason (bad URL included) is STORAGE_PROXY_UPSTREAM_UNAVAILABLE
    await client.aclose()
    log.error("storage proxy upstream request failed", e, {"method": method})  # noqa: TRY400 (create_logger, not logging)
    return _with_cors(error_response_from_code("STORAGE_PROXY_UPSTREAM_UNAVAILABLE", errors_log))

  response_headers = dict(CORS_HEADERS)
  for name in RESPONSE_HEADERS_FORWARDED:
    if value := upstream.headers.get(name):
      response_headers[name] = value
  # Never let a served document be sniffed into something executable.
  response_headers["X-Content-Type-Options"] = "nosniff"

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
