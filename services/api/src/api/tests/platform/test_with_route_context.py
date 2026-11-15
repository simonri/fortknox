"""Port of src/lib/api/__tests__/with-route-context.test.ts.

The TS test mocked requireAuth, getActiveCompanyId, requireWritePermission and isCompanyAdmin; here the wrapper runs
in a small FastAPI app over the real database session, with the auth dependency overridden and the tenancy, auth
and SIE collaborators (PortStubs until their modules land) replaced by recorders. companyAdminRequiredResponse is
auth's too: the double builds the same envelope from error_response_from_code, as require-write.ts does.
"""

import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.auth import service as auth_service
from api.auth.schemas import UserInfo
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, request_user, with_route_context
from api.companies import service as companies_service
from api.logging import Logger
from api.postgres import get_db_session
from api.settings import Environment, settings
from api.sie import service as sie_service
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response
from structlog.testing import capture_logs

COMPANY = UUID("00000000-0000-4000-8000-0000000000c1")
USER = UserInfo(sub="auth0|route-context-user", email="route-context@example.com", name="R", picture=None)
REQUEST_ID = re.compile(r"^req_")


@dataclass
class Collaborators:
  user: UserInfo | None = field(default_factory=lambda: USER)
  company_id: UUID | None = COMPANY
  company_calls: list[UUID] = field(default_factory=list)
  write_calls: list[tuple[AsyncSession, UUID, UUID | None]] = field(default_factory=list)
  write_result: auth_service.WritePermissionResult = field(default_factory=lambda: auth_service.WritePermissionResult(ok=True))
  admin_calls: list[tuple[AsyncSession, UUID]] = field(default_factory=list)
  admin_result: bool | Exception = True
  lease: Callable[[Callable[[], Awaitable[Response]]], Awaitable[Response]] | None = None
  lease_calls: list[tuple[UUID, str]] = field(default_factory=list)
  handler_calls: list[RouteContext] = field(default_factory=list)


@pytest.fixture
def collab(monkeypatch: pytest.MonkeyPatch) -> Collaborators:
  c = Collaborators()

  async def get_active_company_id(session: AsyncSession, user_id: UUID) -> UUID | None:
    c.company_calls.append(user_id)
    return c.company_id

  async def require_write_permission(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> Any:
    c.write_calls.append((session, user_id, company_id))
    return c.write_result

  async def is_company_admin(session: AsyncSession, company_id: UUID) -> bool:
    c.admin_calls.append((session, company_id))
    if isinstance(c.admin_result, Exception):
      raise c.admin_result
    return c.admin_result

  def company_admin_required_response(log: Logger, request_id: str) -> JSONResponse:
    return error_response_from_code(
      "FORBIDDEN",
      log,
      request_id=request_id,
      message_sv="Bara företagets ägare eller en administratör kan göra det här.",
      message_en="Only the company owner or an administrator can do this.",
      details={"required_roles": ["owner", "admin"]},
    )

  async def with_sie_period_read(session: AsyncSession, company_id: UUID, purpose: str, fn: Callable[[], Awaitable[Response]]) -> Response:
    c.lease_calls.append((company_id, purpose))
    assert c.lease is not None
    return await c.lease(fn)

  monkeypatch.setattr(companies_service, "get_active_company_id", get_active_company_id)
  monkeypatch.setattr(auth_service, "require_write_permission", require_write_permission)
  monkeypatch.setattr(auth_service, "is_company_admin", is_company_admin)
  monkeypatch.setattr(auth_service, "company_admin_required_response", company_admin_required_response)
  monkeypatch.setattr(sie_service, "with_sie_period_read", with_sie_period_read)
  return c


def _ok(c: Collaborators) -> Callable[..., Awaitable[Response]]:
  async def handler(request: Request, ctx: RouteContext) -> Response:
    c.handler_calls.append(ctx)
    return JSONResponse({"ok": True})

  return handler


@pytest_asyncio.fixture
async def make_client(session: AsyncSession, collab: Collaborators) -> Any:
  clients: list[httpx.AsyncClient] = []

  def build(path: str, route: Callable[..., Awaitable[Response]], method: str = "GET") -> httpx.AsyncClient:
    app = FastAPI()
    app.add_api_route(path, route, methods=[method])
    app.dependency_overrides[get_db_session] = lambda: session
    app.dependency_overrides[request_user] = lambda: collab.user
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
    clients.append(client)
    return client

  yield build
  for client in clients:
    await client.aclose()


@pytest.fixture
def development() -> Iterator[None]:
  previous = (settings.ENV, settings.EXPOSE_TIMING_HEADERS)
  settings.ENV, settings.EXPOSE_TIMING_HEADERS = Environment.testing, ""
  yield
  settings.ENV, settings.EXPOSE_TIMING_HEADERS = previous


class TestWithRouteContext:
  @pytest.mark.asyncio
  async def test_resolves_the_company_once_and_hands_it_to_the_write_guard_on_write_routes(
    self, collab: Collaborators, make_client: Any, session: AsyncSession
  ) -> None:
    client = make_client("/api/test", with_route_context("test.write", require_write=True)(_ok(collab)), "POST")
    res = await client.post("/api/test")
    assert res.status_code == 200
    assert len(collab.company_calls) == 1
    assert len(collab.write_calls) == 1
    guard_session, user_id, company_id = collab.write_calls[0]
    assert guard_session is session
    assert company_id == COMPANY
    assert len(collab.handler_calls) == 1
    ctx = collab.handler_calls[0]
    assert ctx.company_id == COMPANY
    assert ctx.user.id == user_id
    assert ctx.user.email == USER.email

  @pytest.mark.asyncio
  async def test_never_invokes_the_write_guard_on_read_routes(self, collab: Collaborators, make_client: Any) -> None:
    client = make_client("/api/test", with_route_context("test.read")(_ok(collab)))
    res = await client.get("/api/test")
    assert res.status_code == 200
    assert len(collab.company_calls) == 1
    assert collab.write_calls == []

  @pytest.mark.asyncio
  async def test_passes_the_guard_403_through_with_a_request_id_and_skips_the_handler(self, collab: Collaborators, make_client: Any) -> None:
    collab.write_result = auth_service.WritePermissionResult(ok=False, response=JSONResponse({"error": "viewer"}, status_code=403))
    client = make_client("/api/test", with_route_context("test.write", require_write=True)(_ok(collab)), "POST")
    res = await client.post("/api/test")
    assert res.status_code == 403
    assert REQUEST_ID.match(res.headers["x-request-id"])
    assert collab.handler_calls == []

  @pytest.mark.asyncio
  async def test_asks_the_owner_admin_predicate_for_the_resolved_company_instead_of_the_write_guard(
    self, collab: Collaborators, make_client: Any, session: AsyncSession
  ) -> None:
    client = make_client("/api/test", with_route_context("test.admin", require_admin=True)(_ok(collab)), "PATCH")
    res = await client.patch("/api/test")
    assert res.status_code == 200
    assert collab.admin_calls == [(session, COMPANY)]
    # Owner and admin are non-viewer roles: the write guard would be a second round trip that can only agree.
    assert collab.write_calls == []
    assert len(collab.handler_calls) == 1

  @pytest.mark.asyncio
  async def test_answers_the_canonical_403_envelope_with_a_request_id_when_the_predicate_says_no(self, collab: Collaborators, make_client: Any) -> None:
    collab.admin_result = False
    client = make_client("/api/test", with_route_context("test.admin", require_admin=True, require_write=True)(_ok(collab)), "PATCH")
    res = await client.patch("/api/test")
    assert res.status_code == 403
    assert REQUEST_ID.match(res.headers["x-request-id"])
    body = res.json()
    assert body["error"]["code"] == "FORBIDDEN"
    assert body["error"]["message"] == "Bara företagets ägare eller en administratör kan göra det här."
    assert body["error"]["details"]["required_roles"] == ["owner", "admin"]
    assert collab.handler_calls == []
    assert collab.write_calls == []

  @pytest.mark.asyncio
  async def test_answers_500_not_403_when_the_admin_predicate_cannot_be_evaluated(self, collab: Collaborators, make_client: Any) -> None:
    collab.admin_result = RuntimeError("rpc unavailable")
    client = make_client("/api/test", with_route_context("test.admin", require_admin=True)(_ok(collab)), "PATCH")
    res = await client.patch("/api/test")
    assert res.status_code == 500
    assert collab.handler_calls == []

  @pytest.mark.asyncio
  async def test_never_asks_the_admin_predicate_on_routes_that_did_not_opt_in(self, collab: Collaborators, make_client: Any) -> None:
    client = make_client("/api/test", with_route_context("test.write", require_write=True)(_ok(collab)), "POST")
    await client.post("/api/test")
    assert collab.admin_calls == []

  @pytest.mark.asyncio
  async def test_returns_company_context_missing_before_the_guard_when_no_company_resolves(self, collab: Collaborators, make_client: Any) -> None:
    collab.company_id = None
    client = make_client("/api/test", with_route_context("test.write", require_write=True)(_ok(collab)), "POST")
    res = await client.post("/api/test")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "COMPANY_CONTEXT_MISSING"
    assert collab.write_calls == []

  @pytest.mark.asyncio
  async def test_returns_401_from_require_auth_untouched_except_for_the_request_id(self, collab: Collaborators, make_client: Any) -> None:
    collab.user = None
    client = make_client("/api/test", with_route_context("test.read")(_ok(collab)))
    res = await client.get("/api/test")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}
    assert REQUEST_ID.match(res.headers["x-request-id"])
    assert collab.company_calls == []

  @pytest.mark.asyncio
  async def test_emits_a_server_timing_header_with_the_auth_company_and_handler_phases(
    self, collab: Collaborators, make_client: Any, development: None
  ) -> None:
    client = make_client("/api/test", with_route_context("test.read")(_ok(collab)))
    res = await client.get("/api/test")
    assert re.fullmatch(r"auth;dur=\d+, company;dur=\d+, handler;dur=\d+", res.headers["server-timing"])

  @pytest.mark.asyncio
  async def test_keeps_the_phases_in_the_op_completed_log_but_off_the_response_in_production(
    self, collab: Collaborators, make_client: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ENV", Environment.production)
    monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", "")
    client = make_client("/api/test", with_route_context("test.read")(_ok(collab)))
    with capture_logs() as logs:
      res = await client.get("/api/test")
    assert res.status_code == 200
    assert "server-timing" not in res.headers
    completed = next(line for line in logs if line["event"] == "op completed")
    assert isinstance(completed["authMs"], int)
    assert isinstance(completed["handlerMs"], int)

    monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", "true")
    opted_in = await client.get("/api/test")
    assert opted_in.headers["server-timing"].startswith("auth;dur=")

  @pytest.mark.asyncio
  async def test_refuses_an_export_before_building_it_while_an_import_is_unfinished(self, collab: Collaborators, make_client: Any) -> None:
    async def held(fn: Callable[[], Awaitable[Response]]) -> Response:
      # begin_sie_period_read answered SIE_IMPORT_HOLD: the lease is refused before the export is built.
      return JSONResponse({"error": {"code": "SIE_IMPORT_HOLD"}}, status_code=409)

    collab.lease = held
    client = make_client("/api/test", with_route_context("report.test.pdf", require_complete_ledger=True)(_ok(collab)))
    res = await client.get("/api/test")
    assert res.status_code == 409
    assert collab.handler_calls == []

  @pytest.mark.asyncio
  async def test_holds_an_export_through_generation_and_returns_what_the_lease_validated(self, collab: Collaborators, make_client: Any) -> None:
    events: list[str] = []

    async def lease(fn: Callable[[], Awaitable[Response]]) -> Response:
      events.append("begin")
      response = await fn()
      events.append("finish")
      return response

    async def handler(request: Request, ctx: RouteContext) -> Response:
      assert events == ["begin"]
      events.append("generate")
      return PlainTextResponse("file", headers={"Content-Disposition": "attachment"})

    collab.lease = lease
    client = make_client("/api/test", with_route_context("report.test.pdf", require_complete_ledger=True)(handler))
    res = await client.get("/api/test")
    assert res.text == "file"
    assert events == ["begin", "generate", "finish"]
    assert collab.lease_calls == [(COMPANY, "report_export")]

  @pytest.mark.asyncio
  async def test_keeps_on_screen_json_available_when_the_same_route_also_downloads_a_filing(self, collab: Collaborators, make_client: Any) -> None:
    async def handler(request: Request, ctx: RouteContext) -> Response:
      return JSONResponse({"data": []})

    route = with_route_context("report.test", require_complete_ledger=lambda request: request.query_params.get("format") == "sru")(handler)
    client = make_client("/api/test", route)
    res = await client.get("/api/test", params={"format": "json"})
    assert res.status_code == 200
    assert collab.lease_calls == []
