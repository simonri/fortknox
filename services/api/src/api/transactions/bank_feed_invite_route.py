"""The door of the token routes under /koppla/{token} (port of src/lib/bank-feed/invite-route.ts, ported early by
banking.api.10): the signatory link (bank_feed_invites) is the authentication, so every route resolves the token first
and then runs the same bank feed service functions as the session routes under /bank/open-payments, as the person who
sent the link, for the company the link names.

No session: the posture of /payslip/{token}. The per-token limiter bounds abuse of a leaked link; the clear token is
never logged (the logger gets the invite id).
"""

import functools
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

import structlog
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.common.db import DBContext, set_session_context
from api.common.errors import error_response, error_response_from_code
from api.common.token_rate_limit import create_token_rate_limiter
from api.common.zod import js_trim
from api.companies.scoping import clear_scope, scope_session
from api.postgres import DBSession
from api.transactions.bank_feed_invites import CONSUMED_INVITE_GRACE_MS, is_valid_invite_token_format, resolve_invite_token
from api.transactions.operation_context import OperationContext
from api.transactions.payments.order_request_signer import signer_from_request

# 60 requests per token per 10 minutes for everything a sitting does by hand (one start, a few restarts, one selection,
# one sync, the verification). The consent poll is the one call the flow itself makes once a second while the bank's
# BankID is open (two steps of up to 90 s each, Svea twice), so it has a budget of its own. Process-local, like the
# payslip limiter.
general_limiter = create_token_rate_limiter(max=60, window_ms=10 * 60_000)
poll_limiter = create_token_rate_limiter(max=900, window_ms=10 * 60_000)


def typed_personal_number(value: str | None) -> str | None:
  """The typed personnummer as the routes read it: trimmed, or None when nothing was typed."""
  return js_trim(value or "") or None


@dataclass(frozen=True, slots=True)
class InviteRouteContext:
  """`op` is the operation context the bank feed service takes: the company of the link, acting as its sender."""

  request: Request
  invite: dict[str, Any]
  session: AsyncSession
  op: OperationContext
  log: Any
  request_id: str

  def signer(self, personal_number: str | None, psu_authoriser_id: str | None = None) -> dict[str, Any]:
    """The signer for a bank call: the firmatecknare's typed personnummer with the request's IP and user agent, and
    never the sender's number on file (lookupOnFile False). None when nothing was typed: the service then refuses the
    calls that need a PSU, and routes that always need one answer signer_required() first. A Nordea Corporate Netbank
    logon id the firmatecknare typed comes along."""
    return {**signer_from_request(self.request, typed_personal_number(personal_number), psu_authoriser_id), "lookupOnFile": False}

  def signer_required(self) -> Response:
    """400 BANK_CONSENT_PERSONAL_NUMBER_REQUIRED: a signatory call without a typed personnummer."""
    return error_response_from_code(
      "BANK_CONSENT_PERSONAL_NUMBER_REQUIRED", self.log, request_id=self.request_id, reason="signatory call without a typed personnummer"
    )


def with_invite_token(
  operation: str, *, stage: Literal["open", "follow_up"], limiter: Literal["general", "poll"] = "general"
) -> Callable[[Callable[..., Awaitable[Response]]], Callable[..., Awaitable[Response]]]:
  """withInviteToken: wrap a token route. `operation` names the route in the logs the way the session routes name theirs.
  `stage` 'open': the link must be unconsumed (banks, start, select, the abandon delete); 'follow_up': the calls the
  sitting that consumed the link still makes (poll, restart, sync, the connection read, the verification) keep answering
  for CONSUMED_INVITE_GRACE_MS after consumption. The handler takes `ctx` and the path parameters it names."""

  def decorate(handler: Callable[..., Awaitable[Response]]) -> Callable[..., Awaitable[Response]]:
    own = {name: p for name, p in inspect.signature(handler).parameters.items() if name != "ctx"}

    @functools.wraps(handler)
    async def endpoint(*, request: Request, session: DBSession, token: str, **params: Any) -> Response:
      request_id = str(uuid4())
      log = structlog.get_logger("koppla").bind(requestId=request_id, operation=operation)
      if not is_valid_invite_token_format(token):
        return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason="malformed signatory token")
      if not (poll_limiter if limiter == "poll" else general_limiter).allow(token):
        return error_response_from_code("RATE_LIMITED", log, request_id=request_id, reason="signatory token over its budget")
      resolved = await resolve_invite_token(session, token, allow_consumed_within_ms=CONSUMED_INVITE_GRACE_MS if stage == "follow_up" else 0)
      if not resolved.ok or resolved.invite is None:
        return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason=f"signatory link {resolved.reason}")
      invite = resolved.invite
      company_id = UUID(invite["company_id"])
      log = log.bind(companyId=str(company_id), inviteId=invite["id"])
      # The TS acted with the service role: no user in the triggers' context, the link as the label.
      await set_session_context(session, DBContext(company_id=company_id, actor_type="system", actor_label="signatory-link"))
      scope_session(session, company_id)
      ctx = InviteRouteContext(
        request=request,
        invite=invite,
        session=session,
        op=OperationContext(session=session, company_id=company_id, user_id=UUID(invite["created_by"]), log=log),
        log=log,
        request_id=request_id,
      )
      try:
        return await handler(ctx=ctx, **({"token": token} if "token" in own else {}), **params)
      except Exception as e:
        return error_response(e, log, request_id=request_id)
      finally:
        clear_scope(session)

    keyword = inspect.Parameter.KEYWORD_ONLY
    endpoint.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
      [
        inspect.Parameter("request", keyword, annotation=Request),
        inspect.Parameter("session", keyword, annotation=DBSession),
        inspect.Parameter("token", keyword, annotation=str),
        *[p.replace(kind=keyword) for name, p in own.items() if name != "token"],
      ],
      return_annotation=Response,
    )
    return endpoint

  return decorate
