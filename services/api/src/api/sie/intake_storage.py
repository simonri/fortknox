"""Uploading an SIE file straight to storage, as Supabase's signed uploads of the `sie-files` bucket did:

PUT /storage/v1/object/upload/sign/sie-files/<company>/sie-intake/<id>.se?token=...

POST /import/sie/upload names the path and signs the token (createSignedUploadUrl), which is the only credential: it
allows one upload of exactly that path for two hours. The parse and execute routes then read the file by its path."""

import time
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.documents_bucket import DUPLICATE_MESSAGE, SIGNED_UPLOAD_TTL_SECONDS, SIGNING_UNCONFIGURED_MESSAGE, sign_object_token, verify_object_token
from api.bookkeeping.storage_proxy import read_body_with_cap
from api.common.file_storage import file_storage
from api.sie.intake import SIE_FILES_BUCKET
from api.sie.job_contract import FILE_BYTES

storage_router = APIRouter(tags=["storage"])

_UPLOAD_ROUTE = f"/storage/v1/object/upload/sign/{SIE_FILES_BUCKET}/"
# Another operation than the documents bucket's "upload", so neither bucket's token opens the other.
_OPERATION = f"upload:{SIE_FILES_BUCKET}"


def create_signed_sie_upload(company_id: UUID) -> tuple[str, str]:
  """The path one new file may be uploaded to, and the token for it."""
  path = f"{company_id}/sie-intake/{uuid4()}.se"
  token = sign_object_token(_OPERATION, path, int(time.time()) + SIGNED_UPLOAD_TTL_SECONDS)
  if token is None:
    raise RuntimeError(SIGNING_UNCONFIGURED_MESSAGE)
  return path, token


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
