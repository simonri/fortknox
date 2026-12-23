"""One wrapper that gives every internal API route the same shape (port of lib/api/with-route-context.ts, ported
early by platform.api.01):

- a request id (`req_<uuid>`), bound into the logger, the error envelope and the X-Request-Id response header;
- the request's trace scope (api.common.observability.trace_context): the trace of a valid `traceparent` header, else
  a new one, bound to the logger and named on the response in X-Trace-Id;
- the authenticated user (401 {"error": "Unauthorized"} otherwise, requireAuth's body) and the active company
  (COMPANY_CONTEXT_MISSING when there is none, TRANSIENT_ERROR when the resolution itself failed), both set as the
  transaction context the audit triggers read; every answer after the company resolved names it in
  x-active-company-id;
- the tab check (a write from a tab that shows another company answers ACTIVE_COMPANY_CHANGED), the invoicer role's
  allowlist, the write and owner/admin guards, the package start gate, the uuid path parameters and the SIE read lease
  for file exports;
- the handler run as the signed-in user's commit actor, so every verifikat it posts records who committed it;
- one `op completed` log line with the per-phase durations, mirrored in Server-Timing outside production;
- any exception turned into the canonical error envelope (errorResponse), logged at warn below 500.

    @router.post("/invoices/{id}/send")
    @with_route_context("invoice.send", require_write=True, uuid_params=INVOICE_ID_PARAMS)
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
from starlette.responses import Response, StreamingResponse

from api.auth import company_scoped_client, invoicer_role
from api.auth import service as auth_service
from api.auth.dependencies import InvalidTokenError, authenticate_token
from api.auth.schemas import UserInfo
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db import DBContext, set_session_context
from api.common.errors import error_response, error_response_from_code
from api.common.observability.timing_headers import should_expose_timing_headers
from api.common.observability.trace_context import run_request_in_trace, trace_id_from_request
from api.common.uuid_params import UuidParamCodes, malformed_uuid_param
from api.companies import service as companies_service
from api.companies.active_company import ActiveCompanyFacts, CompanyContextError
from api.companies.member_permissions import shadow as permission_shadow
from api.companies.member_permissions.shadow import TodayOutcome
from api.companies.modules import package_doors, package_gate
from api.companies.scoping import clear_scope, scope_session
from api.companies.tab_guard import ACTIVE_COMPANY_HEADER, TAB_COMPANY_HEADER, should_refuse_for_tab_company
from api.logging import Logger
from api.models.user import User
from api.postgres import DBSession
from api.sie import service as sie_service

type Handler = Callable[..., Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class RouteContext:
  # Stable id for this HTTP request: in logs, the error envelope and X-Request-Id.
  request_id: str
  # Logger bound with requestId, traceId, operation, userId and companyId.
  log: Logger
  user: User
  # The request's session. For the invoicer role on a `scoped` route it is a session that can only reach
  # `company_id` (api.auth.company_scoped_client).
  session: AsyncSession
  # The resolved active company: a company the caller is a current member of (getActiveCompanyId validates the
  # membership), so a handler may read it; mutating routes add require_write.
  company_id: UUID
  # The caller's role in `company_id` when the resolution already read it. None means NOT KNOWN, never "no role":
  # hand it to the role guards as a known value and they read company_members only when it is missing.
  role: str | None = None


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


def with_active_company_header(response: Response, company_id: UUID | str) -> Response:
  """The response with x-active-company-id naming the company the server acted on. A response whose headers refuse
  the change is rebuilt around the same body; any failure returns it as it was."""
  try:
    response.headers[ACTIVE_COMPANY_HEADER] = str(company_id)
    return response
  except Exception:  # immutable headers: rebuild below, as the TS catch did
    try:
      rebuilt: Response
      if isinstance(response, StreamingResponse):
        rebuilt = StreamingResponse(response.body_iterator, status_code=response.status_code)
      else:
        rebuilt = Response(content=response.body, status_code=response.status_code)
      # The same headers (content-length included: the body is the same bytes), then the company.
      rebuilt.raw_headers = list(response.raw_headers)
      rebuilt.headers[ACTIVE_COMPANY_HEADER] = str(company_id)
      rebuilt.background = response.background
      return rebuilt
    except Exception:  # the answer is still correct without the header: send it as it is
      return response


@dataclass(frozen=True, slots=True)
class SessionCompany:
  """The active company of a session request (`company_id`), or the answer when there is none (`response`)."""

  company_id: UUID | None = None
  response: Response | None = None


async def resolve_session_company(session: AsyncSession, user_id: UUID, facts: ActiveCompanyFacts, log: Logger, request_id: str) -> SessionCompany:
  """The active company of a session request, or the answer when there is none:

  - the user has no company to resolve: COMPANY_CONTEXT_MISSING (400);
  - the resolution failed (CompanyContextError 'resolution_failed': a query that got no answer): TRANSIENT_ERROR
    (503, retryable). The active company is unknown for the moment, not absent, and no other company is tried in
    its place.

  `facts` receives what the resolution reported (the caller's role). Any other exception is not an answer about the
  company and propagates."""
  try:
    company_id = await companies_service.get_active_company_id(session, user_id, facts)
  except CompanyContextError as err:
    if err.code != "resolution_failed":
      raise
    log.exception("failed to resolve active company")
    return SessionCompany(response=error_response_from_code("TRANSIENT_ERROR", log, request_id=request_id, reason="active company resolution failed"))
  if company_id is None:
    return SessionCompany(response=error_response_from_code("COMPANY_CONTEXT_MISSING", log, request_id=request_id))
  return SessionCompany(company_id=company_id)


def with_route_context(
  operation: str,
  *,
  require_write: bool = False,
  require_admin: bool = False,
  require_complete_ledger: bool | Callable[[Request], bool] = False,
  uuid_params: UuidParamCodes | None = None,
) -> Callable[[Handler], Handler]:
  """`require_admin` asks the database the owner/admin predicate the admin-only policies used
  (user_is_company_admin) and implies `require_write`; `require_complete_ledger` (or a predicate on the request)
  holds a file export to a ledger without an unfinished import; `uuid_params` names the path parameters that name a
  uuid row, each with the code the route answers for a row that is not there (api.common.uuid_params): a value that
  is not a uuid is answered with it in the handler's place, after the auth, company and role gates."""

  def decorate(handler: Handler) -> Handler:
    signature = inspect.signature(handler)
    own = [p for name, p in signature.parameters.items() if name not in ("request", "ctx")]
    takes_request = "request" in signature.parameters

    async def handle(request: Request, route_session: AsyncSession, route_user: UserInfo | None, params: dict[str, Any], trace_id: str) -> Response:
      request_id = f"req_{uuid4()}"
      start = time.perf_counter()
      log: Logger = structlog.get_logger(f"api/{operation}").bind(requestId=request_id, traceId=trace_id, operation=operation)
      # Upgraded as the context resolves, so an unhandled exception is logged with the richest context there is.
      err_log = log
      # The permission shadow, told what the gates below did. It reads nothing and changes nothing; a no-op until the
      # role is known.
      record_shadow: Callable[[TodayOutcome], None] = permission_shadow._noop
      handler_started = False
      # Set once the active company is resolved: every answer from then on names it in x-active-company-id.
      active_company_id: UUID | None = None

      def stamp(response: Response) -> Response:
        return with_active_company_header(response, active_company_id) if active_company_id is not None else response

      pathname = request.url.path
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

        # The resolution also reports the caller's role in that company, so the write guard needs no company_members
        # read of its own.
        resolved = ActiveCompanyFacts()
        company_start = time.perf_counter()
        company = await resolve_session_company(route_session, user.id, resolved, user_log, request_id)
        company_ms = _ms(company_start)
        if company.company_id is None:
          assert company.response is not None
          return company.response
        company_id = company.company_id
        active_company_id = company_id
        company_log = user_log.bind(companyId=str(company_id))

        # A write from a tab that shows another company than the session has active now is refused before anything
        # runs: the tab names its company in x-tab-company-id. No header, no check.
        if should_refuse_for_tab_company(
          method=request.method, pathname=pathname, tab_company_header=request.headers.get(TAB_COMPANY_HEADER), active_company_id=str(company_id)
        ):
          user_log.warning("write refused: the tab shows another company than the active one")
          return stamp(error_response_from_code("ACTIVE_COMPANY_CHANGED", company_log, request_id=request_id))

        record_shadow = permission_shadow.session_shadow(
          door=f"session:{operation}", method=request.method, pathname=f"/api{pathname}", company_id=str(company_id), user_id=str(user.id), role=resolved.role
        )

        # The invoicing-only role reaches the routes on its allowlist and nothing else. A scoped route runs its
        # handler with a session that can only reach this company. A role the resolution did not report is never the
        # invoicer.
        handler_session: Any = route_session
        if invoicer_role.is_invoicer_role(resolved.role):
          access = invoicer_role.invoicer_route_access(request.method, f"/api{pathname}")
          if not access:
            user_log.warning("invoicer role refused outside its routes")
            record_shadow(TodayOutcome("deny", code="INVOICER_ROUTE_NOT_ALLOWED", by="gate"))
            return stamp(
              error_response_from_code(
                "FORBIDDEN",
                company_log,
                request_id=request_id,
                message_sv="Rollen Fakturering når bara kunder, fakturor, offerter, order och artiklar.",
                message_en="The Invoicing role reaches only customers, invoices, quotes, orders and articles.",
                details={"code": "INVOICER_ROUTE_NOT_ALLOWED"},
              )
            )
          if access == "scoped":
            handler_session = company_scoped_client.create_company_scoped_session({"company_id": str(company_id), "user_id": str(user.id)}, company_log)

        if require_admin:
          if not await auth_service.is_company_admin(route_session, company_id):
            record_shadow(TodayOutcome("deny", code="ADMIN_REQUIRED", by="gate"))
            return stamp(auth_service.company_admin_required_response(company_log, request_id))
        elif require_write:
          # The company and role resolved above are handed over so the guard repeats neither the resolution nor the
          # company_members role read; it reads the role itself only when the resolution could not report it.
          check = await auth_service.require_write_permission(route_session, user.id, company_id=company_id, role=resolved.role)
          if not check.ok:
            user_log.warning("write permission denied")
            record_shadow(TodayOutcome("deny", code="WRITE_REQUIRED", by="gate"))
            refused = check.response or error_response_from_code("FORBIDDEN", user_log, request_id=request_id)
            if "x-request-id" not in refused.headers:
              refused.headers["X-Request-Id"] = request_id
            return stamp(refused)

        # A route that starts new work in a package refuses while the company has that package switched off or
        # winding down. Every other route skips this: the match is in memory. The door catalogs (package doors and the
        # permission shadow) key requests by Accounted's /api paths.
        start_package = package_doors.start_package_for_session_request(request.method, f"/api{pathname}")
        if start_package:
          refusal = await package_gate.package_start_refusal(handler_session, company_id, start_package)
          if refusal:
            return stamp(
              error_response_from_code(
                refusal.code, company_log, request_id=request_id, message_sv=refusal.message_sv, message_en=refusal.message_en, details=refusal.details
              )
            )

        await set_session_context(route_session, DBContext(user_id=user.id, company_id=company_id, actor_type="user"))
        # The request's ORM statements see only this company's CompanyScoped rows (PLAN 4.2, what RLS did).
        scope_session(route_session, company_id)
        ctx = RouteContext(request_id=request_id, log=company_log, user=user, session=handler_session, company_id=company_id, role=resolved.role)
        err_log = ctx.log

        handler_start = time.perf_counter()
        handler_started = True
        # A path id that is not a uuid names no row: the route's not-found, answered in the handler's place before
        # anything queries with it.
        malformed = malformed_uuid_param(request.path_params, uuid_params) if uuid_params else None
        hold = require_complete_ledger(request) if callable(require_complete_ledger) else require_complete_ledger

        async def run() -> Response:
          return await handler(**({"request": request} if takes_request else {}), ctx=ctx, **params)

        async def as_user() -> Response:
          return await sie_service.with_sie_period_read(handler_session, company_id, "report_export", run) if hold else await run()

        try:
          if malformed is not None:
            response = error_response_from_code(malformed.code, ctx.log, request_id=request_id, reason=f"path parameter {malformed.param} is not a uuid")
          else:
            # Every commit the handler makes, however many frames down, is stamped with the signed-in user as its
            # actor. A route that relays someone else, such as an approval, opens its own run_with_actor scope inside.
            response = await run_with_actor(CommitActor(type="user", user_id=ctx.user.id), as_user)
        finally:
          # The scope belongs to this request: a session reused afterwards (tests, background work) starts unscoped.
          clear_scope(route_session)
        handler_ms = _ms(handler_start)
        # A 403 from the handler is a check of its own after the gates passed.
        record_shadow(TodayOutcome("deny", code="HANDLER_FORBIDDEN", by="handler") if response.status_code == 403 else TodayOutcome("allow"))

        if "x-request-id" not in response.headers:
          response.headers["X-Request-Id"] = request_id
        # Separates the wrapper's own overhead (auth, company) from the handler's work; production keeps only the
        # log line.
        if should_expose_timing_headers() and "server-timing" not in response.headers:
          response.headers["Server-Timing"] = f"auth;dur={auth_ms}, company;dur={company_ms}, handler;dur={handler_ms}"
        response = stamp(response)
        ctx.log.info("op completed", durationMs=_ms(start), status=response.status_code, authMs=auth_ms, companyMs=company_ms, handlerMs=handler_ms)
        return response
      except Exception as e:
        # The envelope first, so the log level follows the mapped status: a 4xx domain error is an expected outcome.
        response = stamp(error_response(e, err_log, request_id=request_id))
        if handler_started:
          record_shadow(TodayOutcome("deny", code="HANDLER_FORBIDDEN", by="handler") if response.status_code == 403 else TodayOutcome("allow"))
        if response.status_code < 500:
          err_log.warning("op failed", error=repr(e), durationMs=_ms(start), status=response.status_code)
        else:
          err_log.error("op failed", error=repr(e), durationMs=_ms(start), status=response.status_code)
        return response

    @functools.wraps(handler)
    async def endpoint(
      request: Request, route_session: DBSession, route_user: Annotated[UserInfo | None, Depends(bearer_request_user)], **params: Any
    ) -> Response:
      trace_id = trace_id_from_request(request)
      return await run_request_in_trace(trace_id, lambda: handle(request, route_session, route_user, params, trace_id))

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
