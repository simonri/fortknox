"""The documents bucket's signed object URLs, in Supabase Storage's shape on the API origin (documents_bucket.py).

Accounted handed out Supabase Storage's signed URLs, which Supabase served; Fortknox mints them itself, so it serves
them here (DECISIONS bookkeeping.api.12):

  GET/HEAD  /storage/v1/object/sign/documents/<key>?token=...[&download[=name]]   the object's bytes
  PUT       /storage/v1/object/upload/sign/documents/<key>?token=...              store the bytes once (no overwrite)

The token is the only credential, valid for one operation on exactly one key until it expires. What the browser is
told about the bytes follows the /storage proxy's rule: the stored type only when it is natively inline-safe (PDF,
raster images), otherwise an opaque attachment under OPAQUE_DOCUMENT_CSP, never the uploader's declared type.
"""

from fastapi import APIRouter, Request
from starlette.responses import JSONResponse, Response

from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import DOCUMENTS_BUCKET, DUPLICATE_MESSAGE
from api.bookkeeping.storage_proxy import OPAQUE_DOCUMENT_CSP, inline_safe_mime_type, read_body_with_cap
from api.common.content_disposition import content_disposition, decode_uri_component

router = APIRouter(tags=["storage"])

DOWNLOAD_ROUTE = f"/storage/v1/object/sign/{DOCUMENTS_BUCKET}/"
UPLOAD_ROUTE = f"/storage/v1/object/upload/sign/{DOCUMENTS_BUCKET}/"

# The proxy's cap (api/storage/endpoints.py MAX_UPLOAD_BYTES): above every caller's own.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _error(status: int, error: str, message: str) -> JSONResponse:
  """Supabase Storage's error envelope."""
  return JSONResponse({"statusCode": str(status), "error": error, "message": message}, status_code=status, headers={"X-Content-Type-Options": "nosniff"})


def _object_key(request: Request, route: str) -> str | None:
  """The decoded object key after `route`, from the raw (still percent-encoded) path; None for a malformed escape."""
  raw = request.scope.get("raw_path")
  pathname = raw.decode("latin-1") if raw else request.url.path
  if not pathname.startswith(route):
    return None
  try:
    return decode_uri_component(pathname[len(route) :])
  except ValueError:
    return None


async def _download(request: Request, *, head: bool) -> Response:
  key = _object_key(request, DOWNLOAD_ROUTE)
  token = request.query_params.get("token")
  if not key or not token:
    return _error(400, "InvalidJWT", "Missing token")
  if not bucket_module.verify_object_token(token, "download", key):
    return _error(400, "InvalidJWT", "invalid signature")
  blob, error = await bucket_module.documents_bucket().download(key)
  if blob is None:
    return _error(404, "not_found", error or bucket_module.NOT_FOUND_MESSAGE)
  download = request.query_params.get("download")
  name = download or key.rsplit("/", 1)[-1] or "download"
  mime_type = inline_safe_mime_type(blob.type)
  headers = {"X-Content-Type-Options": "nosniff", "Content-Length": str(len(blob.data))}
  if mime_type:
    headers["Content-Disposition"] = content_disposition("inline" if download is None else "attachment", name)
  else:
    headers["Content-Disposition"] = content_disposition("attachment", name)
    headers["Content-Security-Policy"] = OPAQUE_DOCUMENT_CSP
  return Response(b"" if head else blob.data, media_type=mime_type or "application/octet-stream", headers=headers)


@router.get(f"{DOWNLOAD_ROUTE}{{path:path}}", include_in_schema=False)
async def signed_object_get(request: Request, path: str) -> Response:
  return await _download(request, head=False)


@router.head(f"{DOWNLOAD_ROUTE}{{path:path}}", include_in_schema=False)
async def signed_object_head(request: Request, path: str) -> Response:
  return await _download(request, head=True)


@router.put(f"{UPLOAD_ROUTE}{{path:path}}", include_in_schema=False)
async def signed_object_put(request: Request, path: str) -> Response:
  key = _object_key(request, UPLOAD_ROUTE)
  token = request.query_params.get("token")
  if not key or not token:
    return _error(400, "InvalidJWT", "Missing token")
  if not bucket_module.verify_object_token(token, "upload", key):
    return _error(400, "InvalidJWT", "invalid signature")
  body = await read_body_with_cap(request.stream(), MAX_UPLOAD_BYTES)
  if body is None:
    return _error(413, "Payload too large", "The object exceeded the maximum allowed size")
  content_type = request.headers.get("content-type") or "application/octet-stream"
  error = await bucket_module.documents_bucket().upload(key, body, content_type, upsert=False)
  if error == DUPLICATE_MESSAGE:
    return _error(409, "Duplicate", DUPLICATE_MESSAGE)
  if error:
    return _error(500, "internal", error)
  return JSONResponse({"Key": f"{DOCUMENTS_BUCKET}/{key}"}, headers={"X-Content-Type-Options": "nosniff"})
