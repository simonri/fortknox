"""The door of the token routes under /betala/{token} (port of src/lib/payments/orders/signing-link-route.ts, ported early
by banking.api.10): the payment signing link (order_signing_links) is the authentication, so every route resolves the token
first and then runs the SAME signing functions as the session routes under /payments/signing (order_signing), as the person
who sent the link, for the company the link names.

The posture of with_invite_token (bank_feed_invite_route) for the bank consent's signatory link, kept beside it rather than
generalised so neither link's door changes under the other: no session; a general per-token budget and a poll budget of its
own bound a leaked link; the clear token is never logged (the logger gets the link id). The signer is the firmatecknare's
typed personnummer and never the sender's number on file (lookupOnFile False).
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
from api.companies.scoping import clear_scope, scope_session
from api.postgres import DBSession
from api.transactions.bank_feed_invite_route import typed_personal_number
from api.transactions.bank_feed_invites import is_valid_invite_token_format
from api.transactions.operation_context import OperationContext
from api.transactions.payments.order_request_signer import signer_from_request
from api.transactions.payments.order_signing_links import CONSUMED_SIGNING_LINK_GRACE_MS, resolve_payment_signing_link, signing_link_path

# 60 requests per token per 10 minutes for everything a sitting does by hand (the basket, one start, a few restarts). The
# signing poll is the one call the flow itself makes once a second while BankID is open, so it has a budget of its own.
# Process-local, like the signatory link's limiter.
general_limiter = create_token_rate_limiter(max=60, window_ms=10 * 60_000)
poll_limiter = create_token_rate_limiter(max=900, window_ms=10 * 60_000)


@dataclass(frozen=True, slots=True)
class SigningLinkRouteContext:
  """`op` is the operation context the signing service takes: the company of the link, acting as its sender. `return_path`
  is this link's page: where a signing on the bank's own page comes back."""

  request: Request
  link: dict[str, Any]
  session: AsyncSession
  op: OperationContext
  log: Any
  request_id: str
  return_path: str

  def signer(self, personal_number: str | None, psu_authoriser_id: str | None = None) -> dict[str, Any]:
    """The firmatecknare's typed personnummer (and Nordea Corporate Netbank logon id, when typed) with the request's IP and
    user agent; never the sender's number on file."""
    return {**signer_from_request(self.request, typed_personal_number(personal_number), psu_authoriser_id), "lookupOnFile": False}

  def signer_required(self) -> Response:
    """400 PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED: a signing call without a typed personnummer."""
    return error_response_from_code(
      "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED", self.log, request_id=self.request_id, reason="signing link call without a typed personnummer"
    )


def with_signing_link_token(
  operation: str, *, stage: Literal["open", "follow_up"], limiter: Literal["general", "poll"] = "general"
) -> Callable[[Callable[..., Awaitable[Response]]], Callable[..., Awaitable[Response]]]:
  """withSigningLinkToken: wrap a token route. `operation` names the route in the logs the way the session routes name
  theirs. `stage` 'open': the link must be unconsumed (start, restart); 'follow_up': the calls the sitting that consumed the
  link still makes (the basket, the last poll) keep answering for CONSUMED_SIGNING_LINK_GRACE_MS. Every way a token fails
  (malformed, unknown, expired, consumed, cancelled) answers the same 404. The handler takes `ctx` and the path parameters
  it names."""

  def decorate(handler: Callable[..., Awaitable[Response]]) -> Callable[..., Awaitable[Response]]:
    own = [p for name, p in inspect.signature(handler).parameters.items() if name != "ctx"]

    @functools.wraps(handler)
    async def endpoint(*, request: Request, session: DBSession, token: str, **params: Any) -> Response:
      request_id = str(uuid4())
      log = structlog.get_logger("betala").bind(requestId=request_id, operation=operation)
      if not is_valid_invite_token_format(token):
        return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason="malformed signing link token")
      if not (poll_limiter if limiter == "poll" else general_limiter).allow(token):
        return error_response_from_code("RATE_LIMITED", log, request_id=request_id, reason="signing link token over its budget")
      link = await resolve_payment_signing_link(session, token, allow_consumed_within_ms=CONSUMED_SIGNING_LINK_GRACE_MS if stage == "follow_up" else 0)
      if isinstance(link, str):
        return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason=f"signing link {link}")
      company_id = UUID(link["company_id"])
      log = log.bind(companyId=str(company_id), signingLinkId=link["id"])
      # The TS acted with the service role: no user in the triggers' context, the link as the label.
      await set_session_context(session, DBContext(company_id=company_id, actor_type="system", actor_label="payment-signing-link"))
      scope_session(session, company_id)
      ctx = SigningLinkRouteContext(
        request=request,
        link=link,
        session=session,
        op=OperationContext(session=session, company_id=company_id, user_id=UUID(link["created_by"]), log=log),
        log=log,
        request_id=request_id,
        return_path=signing_link_path(token),
      )
      try:
        return await handler(ctx=ctx, **params)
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
        *[p.replace(kind=keyword) for p in own],
      ],
      return_annotation=Response,
    )
    return endpoint

  return decorate
