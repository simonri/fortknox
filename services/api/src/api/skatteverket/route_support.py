"""What the Skatteverket routes share (src/extensions/general/skatteverket/index.ts): the paywall and role gates, reading the
request, and one wording of every failure."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import structlog
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.requests import Request
from starlette.responses import Response

from api.common.error_messages import user_facing_failure
from api.common.errors import error_response_from_code
from api.common.fetch_with_timeout import is_timeout_error
from api.common.invariants.org_number import FilingIdentityError
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.logger import create_logger
from api.companies.capabilities import capability_blocked_response, require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.integrations.types import ApiRouteHandler, ExtensionContext
from api.skatteverket.api_client import skv_unavailable_answer, skv_unreachable
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.core_actions import NEEDS_RECONSENT_SV, NOT_CONNECTED_SV
from api.skatteverket.resolve_auth import NoReadAuth
from api.skatteverket.token_store import usable_again

log = create_logger("skatteverket")

type SkvHandler = Callable[[Request, ExtensionContext], Awaitable[Response]]

SKV_UNEXPECTED_FAILURE_MESSAGE = "Ett tekniskt fel uppstod i kontakten med Skatteverket. Försök igen om en stund."

SERVICE_DOWN_STATUSES = frozenset({502, 503, 504})
"""A gateway or unavailable answer: the service is down, not refusing this request. A 500 that comes back every time is not cured
by waiting, so it is left out."""

_SKV_WRITE_ROLES = frozenset({"owner", "admin", "member"})


def json_answer(body: Mapping[str, Any], status: int = 200) -> Response:
  return Response(js_stringify(to_js_value(dict(body))), status, media_type="application/json")


def query_param(request: Request, name: str) -> str | None:
  """URLSearchParams.get: the first value of a repeated key."""
  return next(iter(request.query_params.getlist(name)), None)


async def json_body(request: Request) -> Any:
  return json_parse(await request.body())


async def json_body_or_empty(request: Request) -> dict[str, Any]:
  try:
    body = await json_body(request)
  except ValueError:
    return {}
  return body if isinstance(body, dict) else {}


async def _write_role_refusal(ctx: ExtensionContext) -> Response | None:
  """Whether the caller may act at Skatteverket for the company. The effect lands there, so no database policy ever sees it."""
  try:
    async with ctx.session.begin_nested():
      result = await ctx.session.execute(
        text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": ctx.company_id, "u": ctx.user_id}
      )
      role = result.scalar_one_or_none()
  except DBAPIError:
    return JSONResponse({"error": "Behörighetskontroll misslyckades."}, 500)
  if role not in _SKV_WRITE_ROLES:
    message = "Otillräcklig behörighet för att lämna uppgifter till Skatteverket för det här företaget."
    return JSONResponse({"error": message}, 403)
  return None


def skv_route(handler: SkvHandler, *, paid: bool = False, write_role: bool = False) -> ApiRouteHandler:
  """A route behind its gates, answering a failure as skv_error_response words it.

  `paid`: the paywall for the routes that talk to Skatteverket. The declaration file is always free, and so is unlocking: a
  lapsed company can always recover a draft it locked while entitled. `write_role`: owner, admin or member."""

  async def handle(request: Request, ctx: ExtensionContext | None) -> Response:
    if ctx is None:
      raise RuntimeError("Skatteverket's routes run in a company context")
    if paid:
      blocked = await require_capability(ctx.session, ctx.company_id, CAPABILITY.skatteverket)
      if blocked:
        return blocked
    if write_role:
      refused = await _write_role_refusal(ctx)
      if refused:
        return refused
    try:
      return await handler(request, ctx)
    except Exception as err:
      await usable_again(ctx.session)
      return skv_error_response(err)

  return handle


class RedovisareNotCompanyError(Exception):
  """A request named a redovisare that is not the active company's own."""

  code = "SKV_REDOVISARE_NOT_COMPANY"


_AUTH_401 = frozenset({"NOT_CONNECTED", "SESSION_EXPIRED", "REFRESH_EXHAUSTED", "MISSING_SCOPE", "TOKEN_CORRUPTED", "TOKEN_REVOKED"})
"""Reconnecting is the remedy, MISSING_SCOPE included; every other code is a 403."""


def skv_unexpected_failure_message(err: Exception) -> str:
  """The thrown text only when it was written in Swedish for the person; anything else stays in the log (crm#1944)."""
  return skv_unavailable_answer()["messageSv"] if is_timeout_error(err) else user_facing_failure(err, SKV_UNEXPECTED_FAILURE_MESSAGE)


def skv_error_response(err: Exception) -> Response:
  """A failure as the panels read it: {error, code?}."""
  if isinstance(err, SkatteverketAuthError):
    return JSONResponse({"error": err.message, "code": err.code}, 401 if err.code in _AUTH_401 else 403)
  if isinstance(err, FilingIdentityError):
    return JSONResponse({"error": str(err), "code": err.code}, 422)
  if isinstance(err, RedovisareNotCompanyError):
    return error_response_from_code(err.code, structlog.get_logger("skatteverket"))
  if skv_unreachable(err):
    log.warn("skatteverket did not answer", {"cause": str(err.__cause__)})
    answer = skv_unavailable_answer()
    return JSONResponse({"error": answer["messageSv"], "code": answer["code"]}, answer["httpStatus"])
  log.error("API error", err)
  return JSONResponse({"error": skv_unexpected_failure_message(err)}, 500)


def read_auth_failure_response(resolved: NoReadAuth) -> Response:
  """SESSION_EXPIRED makes the panel ask for a reconnect; NOT_CONNECTED keeps its empty state."""
  if resolved.reason == "needs_reconsent":
    return JSONResponse({"error": NEEDS_RECONSENT_SV, "code": "SESSION_EXPIRED"}, 401)
  return JSONResponse({"error": NOT_CONNECTED_SV, "code": "NOT_CONNECTED"}, 401)


def skv_action_failure_response(failure: Mapping[str, Any]) -> Response:
  """A core_actions failure in the envelope the dashboard routes always answered: the paywall 403, the auth codes the reconnect UI
  reads, and Skatteverket's own status and felkod."""
  if failure["code"] == "SKATTEVERKET_CAPABILITY_BLOCKED":
    return capability_blocked_response(CAPABILITY.skatteverket)
  details = failure.get("details") or {}
  if details.get("skv_code"):
    return skv_error_response(SkatteverketAuthError(failure["error"], details["skv_code"]))
  return JSONResponse({"error": failure["error"], "code": details.get("skv_kod", failure["code"])}, details.get("skv_status") or failure["http_status"])
