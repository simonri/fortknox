"""The `sie-files` bucket behind signed URLs, as Supabase Storage served it:

PUT       /storage/v1/object/upload/sign/sie-files/<company>/sie-intake/<id>.se?token=...   store a new file, once
GET/HEAD  /storage/v1/object/sign/sie-files/<key>?token=...[&download[=name]]                an archived file's bytes

POST /import/sie/upload names the path and signs the token (createSignedUploadUrl), which is the only credential: it
allows one upload of exactly that path for two hours. The parse and execute routes then read the file by its path.
sign_sie_files_url signs the original of an SIE arrival (createSignedUrl)."""

import time
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.documents_bucket import (
  DUPLICATE_MESSAGE,
  NOT_FOUND_MESSAGE,
  SIGNED_UPLOAD_TTL_SECONDS,
  SIGNING_UNCONFIGURED_MESSAGE,
  sign_object_token,
  verify_object_token,
)
from api.bookkeeping.storage_proxy import OPAQUE_DOCUMENT_CSP, read_body_with_cap
from api.common.content_disposition import content_disposition
from api.common.file_storage import file_storage
from api.settings import settings
from api.sie.intake import SIE_FILES_BUCKET
from api.sie.job_contract import FILE_BYTES

storage_router = APIRouter(tags=["storage"])

_UPLOAD_ROUTE = f"/storage/v1/object/upload/sign/{SIE_FILES_BUCKET}/"
_DOWNLOAD_ROUTE = f"/storage/v1/object/sign/{SIE_FILES_BUCKET}/"
# Other operations than the documents bucket's "upload" and "download", so neither bucket's token opens the other.
_OPERATION = f"upload:{SIE_FILES_BUCKET}"
_DOWNLOAD = f"download:{SIE_FILES_BUCKET}"


def create_signed_sie_upload(company_id: UUID) -> tuple[str, str]:
  """The path one new file may be uploaded to, and the token for it."""
  path = f"{company_id}/sie-intake/{uuid4()}.se"
  token = sign_object_token(_OPERATION, path, int(time.time()) + SIGNED_UPLOAD_TTL_SECONDS)
  if token is None:
    raise RuntimeError(SIGNING_UNCONFIGURED_MESSAGE)
  return path, token


async def download_sie_file(path: str) -> tuple[bytes | None, str | None]:
  """`storage.from('sie-files').download(path)`: (the bytes, None) or (None, the storage error's message)."""
  try:
    content = await file_storage().get(f"{SIE_FILES_BUCKET}/{path}")
  except Exception as error:
    return None, str(error)
  return (None, NOT_FOUND_MESSAGE) if content is None else (content, None)


async def sign_sie_files_url(path: str, expires_in_seconds: int) -> tuple[str | None, str | None]:
  """`storage.from('sie-files').createSignedUrl(path, ttl)`: (URL, None), or (None, the error) when there is no such
  object or signing is not configured."""
  _, error = await download_sie_file(path)
  if error is not None:
    return None, error
  token = sign_object_token(_DOWNLOAD, path, int(time.time()) + expires_in_seconds)
  if token is None:
    return None, SIGNING_UNCONFIGURED_MESSAGE
  return f"{settings.API_BASE_URL.rstrip('/')}{_DOWNLOAD_ROUTE}{quote(path)}?token={token}", None


def _refusal(status: int, error: str, message: str) -> JSONResponse:
  """Supabase Storage's error envelope."""
  return JSONResponse({"statusCode": str(status), "error": error, "message": message}, status_code=status, headers={"X-Content-Type-Options": "nosniff"})


@storage_router.put(f"{_UPLOAD_ROUTE}{{path:path}}", include_in_schema=False)
async def put_sie_file(request: Request, path: str) -> Response:
  if not verify_object_token(request.query_params.get("token") or "", _OPERATION, path):
    return _refusal(400, "InvalidJWT", "invalid signature")
  body = await read_body_with_cap(request.stream(), FILE_BYTES)
  if body is None:
    return _refusal(413, "Payload too large", "The object exceeded the maximum allowed size")
  key = f"{SIE_FILES_BUCKET}/{path}"
  storage = file_storage()
  if await storage.get(key) is not None:
    return _refusal(409, "Duplicate", DUPLICATE_MESSAGE)
  await storage.put(key, body, request.headers.get("content-type") or "application/octet-stream")
  return JSONResponse({"Key": key}, headers={"X-Content-Type-Options": "nosniff"})


@storage_router.api_route(f"{_DOWNLOAD_ROUTE}{{path:path}}", methods=["GET", "HEAD"], include_in_schema=False)
async def get_sie_file(request: Request, path: str) -> Response:
  """Always an opaque attachment: an SIE file is never shown in the browser."""
  if not verify_object_token(request.query_params.get("token") or "", _DOWNLOAD, path):
    return _refusal(400, "InvalidJWT", "invalid signature")
  content, error = await download_sie_file(path)
  if content is None:
    return _refusal(404, "not_found", error or NOT_FOUND_MESSAGE)
  headers = {
    "X-Content-Type-Options": "nosniff",
    "Content-Length": str(len(content)),
    "Content-Disposition": content_disposition("attachment", request.query_params.get("download") or path.rsplit("/", 1)[-1]),
    "Content-Security-Policy": OPAQUE_DOCUMENT_CSP,
  }
  return Response(b"" if request.method == "HEAD" else content, media_type="application/octet-stream", headers=headers)
