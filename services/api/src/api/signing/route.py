"""The two doors of the signer's side (port of src/lib/signing/route.ts, ported early by corporate.api.01):

  - with_signer_token: /signera/{token}. The link is the authentication, so every route resolves the token first. No session
    user; a general per-token budget and a poll budget of its own bound a leaked link; the clear token is never logged (the
    logger gets the signer id). Every way a token fails answers the same 404. The posture of the payment signing link
    (order_signing_link_route), kept here because the ledger kernel imports no block.
  - with_member_signer: /signing/me/{signer_id}. A logged-in member signs a request addressed to them without the mailed link
    (re-minting a link would stop the mailed one and any signing in progress). with_route_context (MFA, the session) without
    require_write: a board member who is a viewer still signs. The signer row names the company, not the active company.

Past the door both act for the request's company as the TS's service role did: no user in the triggers' context.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

import structlog
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.common.db import DBContext, current_db_context, set_session_context
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.token_rate_limit import TokenRateLimiter, create_token_rate_limiter
from api.companies.scoping import CompanyScope, active_scope, clear_scope, scope_session
from api.logging import Logger
from api.postgres import DBSession
from api.signing import ceremony

# 60 requests per signer per 10 minutes for what a sitting does by hand (the page, the document, a few starts); the poll the
# flow makes once a second while BankID is open has its own budget. Process-local, like the payment signing link's limiters.
general_limiter = create_token_rate_limiter(max=60, window_ms=10 * 60_000)
poll_limiter = create_token_rate_limiter(max=900, window_ms=10 * 60_000)

type LimiterName = Literal["general", "poll"]


@dataclass(frozen=True, slots=True)
class SignerRouteContext:
  request: Request
  scope: ceremony.SignerScope
  log: Logger
  request_id: str


type SignerHandler = Callable[[SignerRouteContext], Awaitable[Response]]


def _limiter(name: LimiterName) -> TokenRateLimiter:
  return poll_limiter if name == "poll" else general_limiter


@asynccontextmanager
async def _as_request_company(session: AsyncSession, company_id: str) -> AsyncIterator[None]:
  scope: CompanyScope | None = active_scope(session)
  context = current_db_context(session)
  await set_session_context(session, DBContext(company_id=UUID(company_id), actor_type="system", actor_label="signing-link"))
  scope_session(session, UUID(company_id))
  try:
    yield
  except BaseException:
    # As sanctioned(): the transaction may be aborted, and the caller needs the original error, not the reset's.
    with suppress(Exception):
      await set_session_context(session, context or DBContext())
    raise
  else:
    await set_session_context(session, context or DBContext())
  finally:
    if scope is None:
      clear_scope(session)
    else:
      scope_session(session, scope.company_id)


async def _handle(handler: SignerHandler, request: Request, session: AsyncSession, resolved: ceremony.ResolvedSigner, log: Logger, request_id: str) -> Response:
  async with _as_request_company(session, resolved.request["company_id"]):
    scope = ceremony.SignerScope(session=session, request=resolved.request, signer=resolved.signer, log=log)
    return await handler(SignerRouteContext(request=request, scope=scope, log=log, request_id=request_id))


def with_signer_token(operation: str, *, limiter: LimiterName = "general") -> Callable[[SignerHandler], Callable[..., Awaitable[Response]]]:
  def decorate(handler: SignerHandler) -> Callable[..., Awaitable[Response]]:
    async def endpoint(request: Request, session: DBSession, token: str) -> Response:
      request_id = str(uuid4())
      log = structlog.get_logger("signera").bind(requestId=request_id, operation=operation)
      try:
        if not _limiter(limiter).allow(f"token:{token}"):
          return error_response_from_code("RATE_LIMITED", log, request_id=request_id, reason="signing token over its budget")
        resolved = await ceremony.resolve_signer_by_token(session, token)
        if isinstance(resolved, str):
          return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason=f"signing token {resolved}")
        log = log.bind(companyId=resolved.request["company_id"], signingRequestId=resolved.request["id"], signerId=resolved.signer["id"])
        return await _handle(handler, request, session, resolved, log, request_id)
      except Exception as e:
        return error_response(e, log, request_id=request_id)

    endpoint.__name__, endpoint.__doc__ = handler.__name__, handler.__doc__
    return endpoint

  return decorate


def with_member_signer(operation: str, *, limiter: LimiterName = "general") -> Callable[[SignerHandler], Callable[..., Awaitable[Response]]]:
  def decorate(handler: SignerHandler) -> Callable[..., Awaitable[Response]]:
    @with_route_context(operation)
    async def endpoint(request: Request, ctx: RouteContext, signer_id: str) -> Response:
      if not is_uuid(signer_id):
        return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="malformed signer id")
      if not _limiter(limiter).allow(f"member:{ctx.user.id}:{signer_id}"):
        return error_response_from_code("RATE_LIMITED", ctx.log, request_id=ctx.request_id, reason="member signer over its budget")
      resolved = await ceremony.resolve_member_signer(ctx.session, signer_id, str(ctx.user.id))
      if resolved == "not_signer":
        return error_response_from_code("SIGNING_NOT_SIGNER", ctx.log, request_id=ctx.request_id)
      if isinstance(resolved, str):
        return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason=f"member signer {resolved}")
      log = ctx.log.bind(signingRequestId=resolved.request["id"], signerId=resolved.signer["id"])
      return await _handle(handler, request, ctx.session, resolved, log, ctx.request_id)

    endpoint.__name__, endpoint.__doc__ = handler.__name__, handler.__doc__
    return endpoint

  return decorate


def end_user_ip(request: Request) -> str:
  """The signer's IP as the proxy forwarded it; BankID requires one."""
  forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
  return forwarded or (request.headers.get("x-real-ip") or "").strip() or "127.0.0.1"
