"""Shared pieces of the invoice-inbox integration's route handlers (src/extensions/general/invoice-inbox/index.ts,
purchasing.api.02): the JSON responses, the path id, the per-company inbox quota, the operation context and the
dashboard door for an operation's failure, and the JS error texts the routes' 400 bodies carry.
"""

import json
import math
import types
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.agent import service as operations
from api.bookkeeping.rows import pg_value
from api.common.db.context import DBContext, current_db_context
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.zod import ZodValidationError
from api.documents.operation_context import OperationContext
from api.integrations.types import ExtensionContext
from api.rate_limit import inbox as inbox_rate_limit
from api.rate_limit.inbox import InboxLimitResult

extension_log = create_logger("invoice-inbox")
# The structured-error envelopes log through structlog; the handlers' own lines go to extension_log as the TS's did.
error_log = structlog.get_logger("invoice-inbox")


# The bank check of never-checked items the inbox list schedules after its answer (api.supplier_invoices.jobs).
CHECK_NEVER_CHECKED_ACTOR = "supplier_invoices.inbox_check_never_checked"


def respond(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
  """NextResponse.json(body, { status, headers }) over PostgREST-shaped values (uuids, timestamps, numerics)."""
  return JSONResponse(pg_value(body), status_code=status, headers=headers)


def unauthorized() -> JSONResponse:
  return respond({"error": "Unauthorized"}, 401)


def path_id(request: Request) -> str | None:
  """`url.searchParams.get('_id')`: the dispatcher's path param, the first occurrence; '' reads as missing."""
  values = request.query_params.getlist("_id")
  return values[0] if values and values[0] else None


def own_sessions(session: AsyncSession) -> Any:
  """Sessions of their own for the writes the TS committed on their own (the inbox quota): a new connection on the
  engine, or a savepoint on the test's connection."""
  return async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")


async def check_inbox_quota(session: AsyncSession, company_id: str) -> InboxLimitResult:
  """checkInboxUploadRateLimit(ctx.supabase, ctx.companyId): 30/min, 500/day per company, fail-open."""
  return await inbox_rate_limit.check_inbox_upload_rate_limit(own_sessions(session), UUID(company_id), ctx=current_db_context(session) or DBContext())


def retry_after_header(limit: InboxLimitResult) -> dict[str, str]:
  """`{ 'Retry-After': String(limit.retryAfterSec ?? 60) }`."""
  return {"Retry-After": str(limit.retry_after_sec if limit.retry_after_sec is not None else 60)}


def operation_context(ctx: ExtensionContext) -> OperationContext:
  """The operation context the shared inbox services take, from the extension's."""
  return OperationContext(session=ctx.session, company_id=UUID(ctx.company_id), user_id=UUID(ctx.user_id), log=extension_log)


def failure_response(outcome: Any, request_id: str | None) -> Response:
  """sessionFailureResponse(outcome, extensionLog, ctx.requestId ?? ''), for an outcome either as a dict (the
  inbox-item actions) or an object (the convert)."""
  if isinstance(outcome, Mapping):
    outcome = types.SimpleNamespace(
      error=outcome.get("error"), code=outcome.get("code"), details=outcome.get("details"), message_sv=outcome.get("messageSv") or outcome.get("message_sv")
    )
  elif not hasattr(outcome, "message_sv"):
    outcome = types.SimpleNamespace(error=outcome.error, code=outcome.code, details=outcome.details, message_sv=None)
  return operations.session_failure_response(outcome, error_log, request_id or "")


# ── JS error texts ────────────────────────────────────────────────────────────────────────────────────────────────

_BEFORE_CODE = ("expected", "origin")


def zod_error_message(error: ZodValidationError) -> str:
  """A ZodError's `message` (Zod 4: JSON.stringify(issues, null, 2)): each issue's own fields around its code, then
  path and message, in the order Zod builds them."""
  issues: list[dict[str, Any]] = []
  for issue in error.issues:
    params = dict(issue.params)
    out: dict[str, Any] = {k: params.pop(k) for k in _BEFORE_CODE if k in params}
    out["code"] = issue.code
    out.update(params)
    out["path"] = list(issue.path)
    out["message"] = issue.message
    issues.append(out)
  return json.dumps(issues, indent=2, ensure_ascii=False, default=str)


def json_error_message(raw: str) -> str:
  """The SyntaxError message V8's JSON.parse throws for `raw` (`await request.json()` on a body that is not JSON)."""
  if not raw.strip():
    return "Unexpected end of JSON input"
  try:
    json.loads(raw)
  except json.JSONDecodeError as e:
    if e.pos >= len(raw):
      return "Unexpected end of JSON input"
    token = raw[e.pos]
    if len(raw) <= 30:
      return f'Unexpected token \'{token}\', "{raw}" is not valid JSON'
    start = max(0, e.pos - 10)
    snippet = raw[start : e.pos + 10]
    return f'Unexpected token \'{token}\', {"..." if start > 0 else ""}"{snippet}"... is not valid JSON'
  return "Unexpected end of JSON input"


class BodyError(Exception):
  """`await request.json()` (or a Schema.parse after it) threw: `message` is the error's message."""

  def __init__(self, message: str) -> None:
    super().__init__(message)
    self.message = message


async def read_json(request: Request) -> Any:
  """`await request.json()`, raising BodyError with V8's message when the body is not JSON."""
  raw = await request.body()
  try:
    return json_parse(raw)
  except (ValueError, RecursionError) as e:
    text_ = raw.decode("utf-8", errors="replace").removeprefix("﻿")
    raise BodyError(json_error_message(text_) if isinstance(e, json.JSONDecodeError) else str(e)) from e


def mb(size: int) -> str:
  """`${size / 1024 / 1024}` as JS prints the number (10, not 10.0)."""
  value = size / 1024 / 1024
  return str(int(value)) if math.isfinite(value) and value == int(value) else repr(value)
