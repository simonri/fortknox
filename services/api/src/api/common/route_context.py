"""One wrapper that gives every internal API route the same shape (port of lib/api/with-route-context.ts, ported
early by platform.api.01):

- a request id (`req_<uuid>`), bound into the logger, the error envelope and the X-Request-Id response header;
- the authenticated user (401 {"error": "Unauthorized"} otherwise, requireAuth's body) and the active company
  (COMPANY_CONTEXT_MISSING otherwise), both set as the transaction context the audit triggers read;
- the write and owner/admin guards, and the SIE read lease for file exports;
- one `op completed` log line with the per-phase durations, mirrored in Server-Timing outside production;
- any exception turned into the canonical error envelope (errorResponse), logged at warn below 500.

    @router.post("/invoices/{id}/send")
    @with_route_context("invoice.send", require_write=True)
    async def send(request: Request, ctx: RouteContext, id: UUID) -> Response: ...

The handler's own parameters (path, query, body, dependencies) stay FastAPI's; `request` and `ctx` are filled in
by the wrapper.
"""

import functools
import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID, uuid4

import structlog
from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.auth import service as auth_service
from api.auth.dependencies import InvalidTokenError, authenticate_token
from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.common.errors import error_response, error_response_from_code
from api.common.observability.timing_headers import should_expose_timing_headers
from api.companies import service as companies_service
from api.companies.scoping import clear_scope, scope_session
from api.logging import Logger
from api.models.user import User
from api.postgres import DBSession
from api.sie import service as sie_service

type Handler = Callable[..., Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class RouteContext:
  # Stable id for this HTTP request: in logs, the error envelope and X-Request-Id.
  request_id: str
  # Logger bound with requestId, operation, userId and companyId.
  log: Logger
  user: User
  session: AsyncSession
  # The resolved active company: a company the caller is a current member of (getActiveCompanyId validates the
  # membership), so a handler may read it; mutating routes add require_write.
  company_id: UUID


# The same bearer scheme as verify_token, so the OpenAPI spec (and the generated client) still marks the route as
# authenticated, but without its 401: a missing token is the wrapper's to answer.
_optional_bearer = HTTPBearer(auto_error=False)


async def request_user(request: Request) -> UserInfo | None:
  """The bearer token's user, or None (the wrapper answers requireAuth's 401). Tests override this dependency.

  It reads the bearer itself rather than depending on `_optional_bearer`, so a router-level dependency on it (the
  session gate in front of every API route) leaves public routes unmarked in the OpenAPI spec; a route that takes the
  user goes through `bearer_request_user`, which carries the marking."""
  credentials = await _optional_bearer(request)
  if credentials is None or not credentials.credentials.strip():
    return None
  try:
    return await authenticate_token(credentials.credentials.strip())
  except InvalidTokenError:
    return None


async def bearer_request_user(
  _credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_optional_bearer)],
  user: Annotated[UserInfo | None, Depends(request_user)],
) -> UserInfo | None:
  """`request_user`, with the route marked as bearer-authenticated in the OpenAPI spec."""
  return user


def _ms(start: float) -> int:
  return round((time.perf_counter() - start) * 1000)


def unauthorized_response() -> JSONResponse:
  """requireAuth's 401."""
  return JSONResponse({"error": "Unauthorized"}, status_code=401)


def with_route_context(
  operation: str,
  *,
  require_write: bool = False,
  require_admin: bool = False,
  require_complete_ledger: bool | Callable[[Request], bool] = False,
) -> Callable[[Handler], Handler]:
  """`require_admin` asks the database the owner/admin predicate the admin-only policies used
  (user_is_company_admin) and implies `require_write`; `require_complete_ledger` (or a predicate on the request)
  holds a file export to a ledger without an unfinished import."""

  def decorate(handler: Handler) -> Handler:
    signature = inspect.signature(handler)
    own = [p for name, p in signature.parameters.items() if name not in ("request", "ctx")]
    takes_request = "request" in signature.parameters

    @functools.wraps(handler)
    async def endpoint(
      request: Request, route_session: DBSession, route_user: Annotated[UserInfo | None, Depends(bearer_request_user)], **params: Any
    ) -> Response:
      request_id = f"req_{uuid4()}"
      start = time.perf_counter()
      log: Logger = structlog.get_logger(f"api/{operation}").bind(requestId=request_id, operation=operation)
      # Upgraded as the context resolves, so an unhandled exception is logged with the richest context there is.
      err_log = log
      try:
        auth_start = time.perf_counter()
        if route_user is None:
          log.warning("auth failed", status=401)
          response = unauthorized_response()
          response.headers["X-Request-Id"] = request_id
          return response
        # requireAuth, as Accounted's wrapper called it: the user, and on hosted the MFA step-up (403 for an AAL1
        # session of a user with a verified factor). It also sets the acting user for the triggers.
        from api.auth.require_auth import require_auth

        auth = await require_auth(route_session, route_user)
        if auth.error is not None or auth.user is None:
          log.warning("auth failed", status=auth.error.status_code if auth.error is not None else 401)
          refused = auth.error or unauthorized_response()
          refused.headers["X-Request-Id"] = request_id
          return refused
        user = auth.user
        auth_ms = _ms(auth_start)
        user_log = log.bind(userId=str(user.id))
        err_log = user_log

        company_id: UUID | None = None
        company_start = time.perf_counter()
        try:
          company_id = await companies_service.get_active_company_id(route_session, user.id)
        except Exception as e:
          user_log.error("failed to resolve active company", error=repr(e))
        company_ms = _ms(company_start)

        if company_id is None:
          return error_response_from_code("COMPANY_CONTEXT_MISSING", user_log, request_id=request_id)

        if require_admin:
          if not await auth_service.is_company_admin(route_session, company_id):
            return auth_service.company_admin_required_response(user_log.bind(companyId=str(company_id)), request_id)
        elif require_write:
          # The company resolved above is handed over so the guard does not resolve it again.
          check = await auth_service.require_write_permission(route_session, user.id, company_id=company_id)
          if not check.ok:
            user_log.warning("write permission denied")
            refused = check.response or error_response_from_code("FORBIDDEN", user_log, request_id=request_id)
            if "x-request-id" not in refused.headers:
              refused.headers["X-Request-Id"] = request_id
            return refused

        await set_session_context(route_session, DBContext(user_id=user.id, company_id=company_id, actor_type="user"))
        # The request's ORM statements see only this company's CompanyScoped rows (PLAN 4.2, what RLS did).
        scope_session(route_session, company_id)
        ctx = RouteContext(request_id=request_id, log=user_log.bind(companyId=str(company_id)), user=user, session=route_session, company_id=company_id)
        err_log = ctx.log

        handler_start = time.perf_counter()
        hold = require_complete_ledger(request) if callable(require_complete_ledger) else require_complete_ledger

        async def run() -> Response:
          return await handler(**({"request": request} if takes_request else {}), ctx=ctx, **params)

        try:
          response = await sie_service.with_sie_period_read(route_session, company_id, "report_export", run) if hold else await run()
        finally:
          # The scope belongs to this request: a session reused afterwards (tests, background work) starts unscoped.
          clear_scope(route_session)
        handler_ms = _ms(handler_start)

        if "x-request-id" not in response.headers:
          response.headers["X-Request-Id"] = request_id
        # Separates the wrapper's own overhead (auth, company) from the handler's work; production keeps only the
        # log line.
        if should_expose_timing_headers() and "server-timing" not in response.headers:
          response.headers["Server-Timing"] = f"auth;dur={auth_ms}, company;dur={company_ms}, handler;dur={handler_ms}"
        ctx.log.info("op completed", durationMs=_ms(start), status=response.status_code, authMs=auth_ms, companyMs=company_ms, handlerMs=handler_ms)
        return response
      except Exception as e:
        # The envelope first, so the log level follows the mapped status: a 4xx domain error is an expected outcome.
        response = error_response(e, err_log, request_id=request_id)
        if response.status_code < 500:
          err_log.warning("op failed", error=repr(e), durationMs=_ms(start), status=response.status_code)
        else:
          err_log.error("op failed", error=repr(e), durationMs=_ms(start), status=response.status_code)
        return response

    keyword = inspect.Parameter.KEYWORD_ONLY
    wrapper_params = [
      inspect.Parameter("request", keyword, annotation=Request),
      inspect.Parameter("route_session", keyword, annotation=DBSession),
      inspect.Parameter("route_user", keyword, annotation=Annotated[UserInfo | None, Depends(bearer_request_user)]),
    ]
    own = [p.replace(kind=keyword) for p in own]
    endpoint.__signature__ = signature.replace(parameters=[*wrapper_params, *own], return_annotation=Response)  # type: ignore[attr-defined]
    return endpoint

  return decorate
