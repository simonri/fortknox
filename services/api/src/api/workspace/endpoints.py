"""Workspace routes:

POST /support/contact   the in-app support form's mail (src/app/api/support/contact/route.ts)
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import Response

from api.common.error_messages import get_error_message
from api.common.js_json import json_parse
from api.companies.context import require_company_id
from api.companies.http import RouteUser, require_auth
from api.middlewares import body_limit
from api.postgres import DBSession
from api.workspace.support_contact import SupportRefusal, send_support_message, validated_message

router = APIRouter(tags=["workspace"])

_BODY_SCHEMA = {
  "requestBody": {
    "required": True,
    "content": {
      "application/json": {"schema": {"type": "object", "properties": {"subject": {"type": "string"}, "message": {"type": "string"}}, "required": ["message"]}},
      "multipart/form-data": {
        "schema": {
          "type": "object",
          "properties": {
            "subject": {"type": "string"},
            "message": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
          },
          "required": ["message"],
        }
      },
    },
  }
}


def _refused(message: Any, status_code: int = 400) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status_code)


def _invalid_body() -> JSONResponse:
  return _refused(get_error_message("Invalid request body", status_code=400))


def _form_text(form: FormData, name: str) -> str | None:
  """FormData.get where it is text: a repeated field's first value, None when that is a file or absent."""
  value = next(iter(form.getlist(name)), None)
  return value if isinstance(value, str) else None


@router.post("/support/contact", summary="Mail a message, with any attachments, to support", response_model=None, openapi_extra=_BODY_SCHEMA)
async def support_contact(request: Request, route_session: DBSession, route_user: RouteUser) -> Response:
  """JSON (`subject`, `message`), or multipart/form-data with `files` too. Answers the address the reply goes to."""
  user = await require_auth(route_session, route_user)
  if isinstance(user, Response):
    return user
  await require_company_id(route_session, user.id)

  subject: Any
  message: Any
  uploads: list[UploadFile] = []
  if "multipart/form-data" in request.headers.get("content-type", ""):
    try:
      # No limit of the form's own: a long message gets its length error below.
      form = await request.form(max_part_size=body_limit(request.url.path))
    except HTTPException:
      return _invalid_body()
    subject, message = _form_text(form, "subject"), _form_text(form, "message")
    uploads = [f for f in form.getlist("files") if isinstance(f, UploadFile)]
  else:
    try:
      body = json_parse(await request.body())
    except ValueError:
      return _invalid_body()
    if body is None:
      raise TypeError("Cannot read properties of null (reading 'subject')")
    subject, message = (body.get("subject"), body.get("message")) if isinstance(body, dict) else (None, None)

  try:
    await send_support_message(user_id=str(user.id), email=user.email, raw_subject=subject, message=validated_message(message), files=uploads)
  except SupportRefusal as refusal:
    return _refused(refusal.message, refusal.status_code)
  # The address the answer goes to (the mail's Reply-To), so the dialog can say where to look for it instead of only
  # "thanks" (accounted#55).
  return JSONResponse({"data": {"sent": True, "reply_to": user.email}})
