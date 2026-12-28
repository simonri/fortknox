# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""The public reminder answer (src/app/api/invoices/reminders/action/route.ts, invoicing.api.02; at the f55bc8614 pin by
invoicing.delta.02), registered on the invoices router. It serves /invoice-action/$token, an unauthenticated page: the
reminder's action_token (32 random bytes, hex) is the only credential, so an unknown one learns nothing.

  POST /invoices/reminders/action          the customer's answer (marked_paid | disputed) and note, once per token
  GET  /invoices/reminders/action?token=   what the page shows

The GET is Fortknox's own: Accounted's page is a server component that reads the reminder itself (loadReminderAnswer and
resolveBrandForCompany); the SPA reads the same view and brand here. Errors are short codes the page maps to text in the
customer's language.
"""

from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.ip import request_client_ip, truncate_ip
from api.common.js_json import json_parse
from api.common.token_rate_limit import create_token_rate_limiter
from api.common.zod import js_trim
from api.companies.branding import resolve_brand_for_company
from api.invoices.endpoints import router
from api.invoices.reminder_answer import REMINDER_ANSWER_ACTIONS, REMINDER_ANSWER_NOTE_MAX, load_reminder_answer, record_reminder_answer
from api.postgres import DBSession

log = structlog.get_logger("api/invoices/reminders/action")

# Process-local, like the payslip link's limiter. A link answers once, so 10 posts per token per 10 minutes covers
# retries and a second tab; the client budget bounds a caller trying made-up tokens, which a per-token limit never sees
# twice.
token_limiter = create_token_rate_limiter(max=10, window_ms=10 * 60_000)
client_limiter = create_token_rate_limiter(max=60, window_ms=10 * 60_000)


def _error(code: str, status_code: int) -> JSONResponse:
  return JSONResponse({"error": code}, status_code=status_code)


def _utf16_length(value: str) -> int:
  """String.length."""
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


@router.post("/invoices/reminders/action", summary="Record a customer's answer to a reminder", response_model=None)
async def respond_to_reminder(request: Request, session: DBSession) -> Response:
  try:
    body = json_parse(await request.body())
  except ValueError:
    # A body that is not JSON is the caller's mistake: answered 400, nothing to log.
    return _error("INVALID_BODY", 400)
  if not isinstance(body, dict):
    body = {}
  token, action, raw_note = body.get("token"), body.get("action"), body.get("note")
  if not isinstance(token, str) or token == "":
    return _error("TOKEN_MISSING", 400)
  if not isinstance(action, str) or action not in REMINDER_ANSWER_ACTIONS:
    return _error("ACTION_INVALID", 400)
  if raw_note is not None and not isinstance(raw_note, str):
    return _error("NOTE_INVALID", 400)
  note = js_trim(raw_note) if isinstance(raw_note, str) else ""
  if _utf16_length(note) > REMINDER_ANSWER_NOTE_MAX:
    return _error("NOTE_TOO_LONG", 400)

  client = truncate_ip(request_client_ip(request.headers))
  if not token_limiter.allow(token) or (client is not None and not client_limiter.allow(client)):
    return _error("RATE_LIMITED", 429)

  try:
    async with session.begin_nested():
      result = await record_reminder_answer(session, token=token, action=action, note=note or None, now=datetime.now(UTC))
  except Exception as e:
    log.error("reminder answer not saved", error=repr(e))
    return _error("FAILED", 500)
  if result == "not_found":
    return _error("LINK_INVALID", 404)
  if result == "already_answered":
    return _error("ALREADY_ANSWERED", 409)
  return JSONResponse({"success": True})


@router.get("/invoices/reminders/action", summary="The reminder behind a public action link", response_model=None)
async def get_reminder_action(request: Request, session: DBSession) -> Response:
  """{view, brand}: ReminderAnswerView and the invoice company's white-label brand (null without one)."""
  token = request.query_params.get("token")
  if not token:
    return _error("TOKEN_MISSING", 400)
  try:
    async with session.begin_nested():
      answer = await load_reminder_answer(session, token)
      brand = await resolve_brand_for_company(answer.company_id, session=session) if answer else None
  except Exception as e:
    log.error("reminder answer page failed", error=repr(e))
    return _error("FAILED", 500)
  if answer is None:
    return _error("LINK_INVALID", 404)
  payload: dict[str, Any] = {
    "view": answer.view,
    "brand": {"appName": brand.app_name, "logoUrl": brand.logo_url} if brand else None,
  }
  return JSONResponse(jsonable_encoder(payload), headers=PRIVATE_NO_STORE_HEADERS)
