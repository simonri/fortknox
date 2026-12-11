"""Ports of the extension dispatcher's tests in src/app/api/extensions/ext/[...path]/__tests__/: route.test.ts (35
cases), route.company-resolution.test.ts (4), route.completion-log.test.ts (4) and route.shadow.test.ts (2), plus cases
for the dispatcher branches the TS files left untested (feature flag, path params, skip_company_context, the
request-id envelope).

Accounted mocked the Supabase client, the company context, the context factory, the MFA predicates, the capability
check, the capability resolver and the role checks. Here requests run through the real route against the migrated
database with real memberships; the MFA outcome, the capability check and the capability resolver are still replaced
where a case forces them, as vi.mock forced them.

The tab-company refusal, the permission shadow and the package start gate are tenancy's and run here (the tenancy
module gate wired them into the dispatcher); the trace scope and the invoicing-only role refusal are owner stubs
(platform, auth) and their cases are needs_stub.

The X-Request-Id header the dispatcher sets is overwritten by the app's RequestContextMiddleware (FOLLOWUPS), so the
cases read the dispatcher's request id from the context and the error envelope, not from the header.
"""

import asyncio
import re
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth import require_auth as require_auth_module
from api.auth.session_gate import api_session_gate
from api.bookkeeping.actor_context import CommitActor, get_actor
from api.common.js_json import js_stringify
from api.common.observability import trace_context
from api.common.route_context import request_user
from api.companies import active_company
from api.companies.member_permissions import shadow_writer
from api.companies.member_permissions.shadow import reset_permission_shadow_for_tests
from api.companies.tab_guard import ACTIVE_COMPANY_HEADER, TAB_COMPANY_HEADER
from api.integrations import endpoints
from api.integrations.completion_log import CompletionLogNote, note_completion_log
from api.integrations.registry import extension_registry
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, set_active_company
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Handler:
  """A route handler that records `(request, ctx)` and answers `response` (JSON 200 `{}` by default)."""

  def __init__(self, response: Any = None) -> None:
    self.response = response
    self.calls: list[tuple[Request, ExtensionContext | None]] = []
    self.query: list[dict[str, str]] = []
    self.bodies: list[bytes] = []

  async def __call__(self, request: Request, ctx: ExtensionContext | None) -> Any:
    self.calls.append((request, ctx))
    self.query.append(dict(request.query_params))
    self.bodies.append(await request.body())
    return self.response if self.response is not None else JSONResponse({})


def register(extension_id: str, *routes: ApiRouteDefinition, name: str = "Test") -> None:
  extension_registry.register(Extension(id=extension_id, name=name, version="1.0.0", api_routes=list(routes)))


@pytest.fixture
def capability(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  """The capability resolver and check, as the TS mocked them: no capability required, and allowed, by default."""
  state: dict[str, Any] = {"required": None, "blocked": None, "calls": []}

  async def require_capability(session: AsyncSession, company_id: Any, key: str) -> Any:
    state["calls"].append((session, company_id, key))
    return state["blocked"]

  monkeypatch.setattr(endpoints.sectors, "required_capability_for_extension_id", lambda _extension_id: state["required"])
  monkeypatch.setattr(endpoints, "require_capability", require_capability)
  return state


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


class TestExtensionCatchAllRoute:
  async def test_returns_400_for_empty_path(self, client: httpx.AsyncClient, capability: dict[str, Any]) -> None:
    response = await client.get("/extensions/ext/")
    assert response.status_code == 400
    assert response.json() == {"error": "Invalid extension route"}
    assert "x-request-id" in response.headers

  async def test_returns_404_for_unknown_extension(self, client: httpx.AsyncClient, capability: dict[str, Any]) -> None:
    response = await client.get("/extensions/ext/nonexistent/foo")
    assert response.status_code == 404
    assert response.json() == {"error": "Extension not found"}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, capability: dict[str, Any]) -> None:
    handler = Handler()
    register("test-ext", ApiRouteDefinition(method="GET", path="/data", handler=handler))

    response = await anonymous(app, "GET", "/extensions/ext/test-ext/data")

    assert response.status_code == 401
    assert handler.calls == []

  async def test_blocks_a_session_that_has_not_completed_mfa_aal2_and_never_dispatches_the_handler(
    self, app: FastAPI, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The dispatcher is the single chokepoint for the whole integration surface, so an AAL1 session on hosted must be
    # rejected before any handler runs.
    handler = Handler()
    register("test-ext", ApiRouteDefinition(method="GET", path="/data", handler=handler))

    # The step-up applies to this user, but only AAL1 has been reached.
    async def not_assured(_info: Any) -> bool:
      return False

    monkeypatch.setattr(require_auth_module, "mfa_step_up_applies", lambda _info: True)
    monkeypatch.setattr(require_auth_module, "session_is_mfa_assured", not_assured)
    # The dispatcher's own requireAuth answer: the session gate in front (Accounted's proxy) refuses first.
    app.dependency_overrides[api_session_gate] = lambda: None
    try:
      response = await client.get("/extensions/ext/test-ext/data")
    finally:
      app.dependency_overrides.pop(api_session_gate, None)

    assert response.status_code == 403
    assert handler.calls == []

  async def test_returns_404_for_unmatched_method_path(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    register("test-ext", ApiRouteDefinition(method="POST", path="/data", handler=Handler()))

    # GET doesn't match POST /data
    response = await client.get("/extensions/ext/test-ext/data")

    assert response.status_code == 404
    assert response.json() == {"error": "Route not found"}

  async def test_dispatches_to_matching_handler_with_context(self, client: httpx.AsyncClient, user: User, company: UUID, capability: dict[str, Any]) -> None:
    handler = Handler(JSONResponse({"banks": []}))
    register("enable-banking", ApiRouteDefinition(method="GET", path="/banks", handler=handler), name="Enable Banking")

    response = await client.get("/extensions/ext/enable-banking/banks")

    assert response.status_code == 200
    assert response.json()["banks"] == []
    assert len(handler.calls) == 1
    request, ctx = handler.calls[0]
    assert request.url.path == "/extensions/ext/enable-banking/banks"
    assert ctx is not None
    assert (ctx.extension_id, ctx.user_id, ctx.company_id) == ("enable-banking", str(user.id), str(company))
    assert ctx.request_id is not None and ctx.request_id.startswith("req_")

  async def test_dispatches_post_requests_correctly(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    handler = Handler(JSONResponse({"ok": True}))
    register("test-ext", ApiRouteDefinition(method="POST", path="/connect", handler=handler))

    response = await client.post("/extensions/ext/test-ext/connect", json={"foo": "bar"})

    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert handler.bodies == [b'{"foo":"bar"}']

  # Paywall: the dispatcher gates every company-context route of an integration that declares a required capability
  # (invoice-inbox -> ai).
  async def test_blocks_a_paid_extension_route_when_the_company_lacks_the_capability_before_the_handler_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, capability: dict[str, Any]
  ) -> None:
    handler = Handler()
    register("invoice-inbox", ApiRouteDefinition(method="GET", path="/items", handler=handler), name="Dokumentinkorg")
    capability["required"] = "ai"
    capability["blocked"] = JSONResponse({"error": "paid", "capability_blocked": True, "capability": "ai"}, status_code=403)

    response = await client.get("/extensions/ext/invoice-inbox/items")

    assert response.status_code == 403
    assert handler.calls == []
    assert [(c[1], c[2]) for c in capability["calls"]] == [(company, "ai")]

  async def test_dispatches_a_paid_extension_route_when_the_company_holds_the_capability(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    handler = Handler(JSONResponse({"data": []}))
    register("invoice-inbox", ApiRouteDefinition(method="GET", path="/items", handler=handler), name="Dokumentinkorg")
    capability["required"] = "ai"
    capability["blocked"] = None  # capability present

    response = await client.get("/extensions/ext/invoice-inbox/items")

    assert response.status_code == 200
    assert len(handler.calls) == 1

  async def test_never_gates_the_skip_auth_ingestion_webhook_of_a_paid_extension_freeze_and_retain(self, app: FastAPI, capability: dict[str, Any]) -> None:
    handler = Handler(JSONResponse({"ok": True}))
    register("invoice-inbox", ApiRouteDefinition(method="POST", path="/inbound", handler=handler, skip_auth=True), name="Dokumentinkorg")
    # Even if the gate would block, the skip_auth branch returns first.
    capability["required"] = "ai"
    capability["blocked"] = JSONResponse({"capability_blocked": True}, status_code=403)

    # An anonymous caller (the provider's webhook) passes the session gate and the dispatcher.
    response = await anonymous(app, "POST", "/extensions/ext/invoice-inbox/inbound", json={})

    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert handler.calls[0][1] is None
    assert capability["calls"] == []


class TestDispatcherBranches:
  async def test_feature_flag_answers_503_unless_exactly_true(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    handler = Handler()
    register("skatteverket", ApiRouteDefinition(method="GET", path="/status", handler=handler))

    monkeypatch.setattr(endpoints.settings, "SKATTEVERKET_ENABLED", "TRUE")
    off = await client.get("/extensions/ext/skatteverket/status")
    monkeypatch.setattr(endpoints.settings, "SKATTEVERKET_ENABLED", "true")
    on = await client.get("/extensions/ext/skatteverket/status")

    assert off.status_code == 503
    assert off.json() == {"error": "Skatteverket-integrationen är inte aktiverad i denna miljö.", "code": "EXTENSION_DISABLED"}
    assert on.status_code == 200
    assert len(handler.calls) == 1

  async def test_path_params_become_underscored_query_params(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    handler = Handler()
    register("test-ext", ApiRouteDefinition(method="POST", path="/items/:id/confirm", handler=handler))

    response = await client.post("/extensions/ext/test-ext/items/abc-1/confirm?_id=old&x=1", json={"a": 1})

    assert response.status_code == 200
    assert handler.query == [{"_id": "abc-1", "x": "1"}]
    assert handler.bodies == [b'{"a":1}']

  async def test_skip_company_context_dispatches_an_authenticated_caller_without_a_company(
    self, app: FastAPI, client: httpx.AsyncClient, capability: dict[str, Any]
  ) -> None:
    handler = Handler()
    register("tic", ApiRouteDefinition(method="GET", path="/lookup", handler=handler, skip_company_context=True))

    anon = await anonymous(app, "GET", "/extensions/ext/tic/lookup")
    response = await client.get("/extensions/ext/tic/lookup")

    assert anon.status_code == 401
    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert handler.calls[0][1] is None

  async def test_error_envelope_gets_the_request_id_and_other_bodies_only_the_header(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    register(
      "test-ext",
      ApiRouteDefinition(method="GET", path="/envelope", handler=Handler(JSONResponse({"error": {"code": "X", "message": "m"}}, status_code=409))),
      ApiRouteDefinition(method="GET", path="/own", handler=Handler(JSONResponse({"error": {"code": "X", "requestId": "req_own"}}, status_code=409))),
      ApiRouteDefinition(method="GET", path="/text", handler=Handler(PlainTextResponse("nope", status_code=400))),
    )

    envelope = await client.get("/extensions/ext/test-ext/envelope")
    own = await client.get("/extensions/ext/test-ext/own")
    plain = await client.get("/extensions/ext/test-ext/text")

    request_id = envelope.json()["error"]["requestId"]
    assert request_id.startswith("req_")
    assert envelope.json() == {"error": {"code": "X", "message": "m", "requestId": request_id}}
    assert envelope.status_code == 409
    assert own.json() == {"error": {"code": "X", "requestId": "req_own"}}
    assert plain.text == "nope"
    assert "x-request-id" in plain.headers

  @pytest.mark.parametrize("own_id", [[], {}])
  async def test_an_array_or_object_request_id_is_kept(self, own_id: Any) -> None:
    # `!body.error.requestId` is false for [] and {} (truthy in JS): the body is left alone.
    response = Response(content=js_stringify({"error": {"code": "X", "requestId": own_id}}), status_code=409, media_type="application/json")
    assert endpoints.decorate_response(response, "req_new") is response

  async def test_the_rewritten_envelope_is_json_stringify(self) -> None:
    # JSON.stringify prints 1.0 as 1; an empty requestId is falsy and replaced.
    response = Response(content=b'{"error":{"code":"X","requestId":""},"n":1.0}', status_code=409, media_type="application/json")
    assert endpoints.decorate_response(response, "req_new").body == b'{"error":{"code":"X","requestId":"req_new"},"n":1}'


class TestDispatcherTenancy:
  """extension_data_insert/update through the write path that works (the context's settings accessor): the
  dispatcher's company context writes only the caller's company rows, with the caller as the audited actor."""

  async def test_settings_writes_reach_only_the_callers_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID, capability: dict[str, Any]
  ) -> None:
    other_company = await insert_company(session, other_user.id, name="Annat AB")
    await insert_company_member(session, other_company, other_user.id, "owner")
    await session.execute(
      text("INSERT INTO extension_data (user_id, company_id, extension_id, key, value) VALUES (:u, :c, 'test-ext', 'settings', CAST(:v AS jsonb))"),
      {"u": other_user.id, "c": other_company, "v": '{"theirs": true}'},
    )

    async def save(_request: Request, ctx: ExtensionContext | None) -> Any:
      assert ctx is not None
      await ctx.settings.set("settings", {"mine": 1})
      await ctx.settings.set("settings", {"mine": 2})
      return JSONResponse({"ok": True})

    register("test-ext", ApiRouteDefinition(method="POST", path="/save", handler=save))

    response = await client.post("/extensions/ext/test-ext/save")

    assert response.status_code == 200
    rows = (await session.execute(text("SELECT company_id, user_id, value FROM extension_data WHERE extension_id = 'test-ext'"))).all()
    assert {(r.company_id, r.user_id): r.value for r in rows} == {
      (other_company, other_user.id): {"theirs": True},
      (company, user.id): {"mine": 2},
    }
    audited = (
      await session.execute(
        text("SELECT action, user_id, company_id FROM audit_log WHERE table_name = 'extension_data' AND company_id = :c"),
        {"c": company},
      )
    ).all()
    assert sorted(a.action for a in audited) == ["INSERT", "UPDATE"]
    assert {(a.user_id, a.company_id) for a in audited} == {(user.id, company)}


async def join_company(session: AsyncSession, user: User, role: str) -> UUID:
  """A company the test user is a `role` member of, made their active one."""
  company_id = await insert_company(session, user.id, name=f"{role.capitalize()}bolaget AB")
  await insert_company_member(session, company_id, user.id, role)
  await set_active_company(session, user.id, company_id)
  return company_id


class TestCharsetAndActor:
  async def test_runs_the_handler_as_the_signed_in_user(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    seen: list[CommitActor | None] = []

    async def book(_request: Request, _ctx: ExtensionContext | None) -> Response:
      seen.append(get_actor())
      return JSONResponse({"ok": True})

    register("test-ext", ApiRouteDefinition(method="POST", path="/book", handler=book))

    response = await client.post("/extensions/ext/test-ext/book", json={})

    assert response.status_code == 200
    assert seen == [CommitActor(type="user")]
    assert get_actor() is None

  # A Swedish JSON body sent without a declared charset is read as Latin-1 by clients that fall back that way, and
  # "är" arrives as "Ã¤r". The bytes were always right; only the declaration was missing.
  async def test_declares_charset_utf_8_on_json_so_swedish_text_cannot_be_read_as_latin_1(
    self, client: httpx.AsyncClient, capability: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(endpoints.settings, "SKATTEVERKET_ENABLED", "")
    register("skatteverket", ApiRouteDefinition(method="GET", path="/status", handler=Handler()))

    response = await client.get("/extensions/ext/skatteverket/status")

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json; charset=utf-8"
    assert "miljö" in response.content.decode("utf-8")
    assert "miljÃ¶" in response.content.decode("latin-1")

  async def test_declares_the_charset_on_the_error_envelope_it_rebuilds_with_a_request_id(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    handler = Handler(JSONResponse({"error": {"code": "NOT_FOUND", "message": "Hittades inte"}}, status_code=404))
    register("test-ext", ApiRouteDefinition(method="GET", path="/missing", handler=handler))

    response = await client.get("/extensions/ext/test-ext/missing")

    assert response.status_code == 404
    assert response.json()["error"]["requestId"].startswith("req_")
    assert response.headers["content-type"] == "application/json; charset=utf-8"

  async def test_does_not_double_a_charset_the_handler_already_declared(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    handler = Handler(Response('{"ok":true}', headers={"content-type": "application/json; charset=UTF-8"}))
    register("test-ext", ApiRouteDefinition(method="GET", path="/declared", handler=handler))

    response = await client.get("/extensions/ext/test-ext/declared")

    assert response.headers["content-type"] == "application/json; charset=UTF-8"

  async def test_leaves_a_non_json_content_type_alone(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    handler = Handler(Response("%PDF-1.7", headers={"content-type": "application/pdf"}))
    register("test-ext", ApiRouteDefinition(method="GET", path="/file", handler=handler))

    response = await client.get("/extensions/ext/test-ext/file")

    assert response.headers["content-type"] == "application/pdf"

  async def test_sends_the_json_of_a_skip_auth_route_with_the_content_type_the_handler_set(self, app: FastAPI, capability: dict[str, Any]) -> None:
    handler = Handler(JSONResponse({"error": {"code": "UNAUTHORIZED", "message": "Nyckeln saknas"}}, status_code=401))
    register("test-ext", ApiRouteDefinition(method="POST", path="/mcp", handler=handler, skip_auth=True))

    response = await anonymous(app, "POST", "/extensions/ext/test-ext/mcp", json={})

    assert response.status_code == 401
    # The requestId is still added to the envelope; only the header is kept.
    assert response.json()["error"]["requestId"].startswith("req_")
    assert response.headers["content-type"] == "application/json"


class TestTabCompany:
  """The company the tab shows: every answer after the company resolved names the active company."""

  @staticmethod
  def register_connect() -> Handler:
    handler = Handler(JSONResponse({"ok": True}))
    register(
      "test-ext",
      ApiRouteDefinition(method="POST", path="/connect", handler=handler),
      ApiRouteDefinition(method="GET", path="/status", handler=handler),
    )
    return handler

  async def test_refuses_a_write_from_a_tab_that_shows_another_company_before_the_handler_runs(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    handler = self.register_connect()

    response = await client.post("/extensions/ext/test-ext/connect", json={"foo": "bar"}, headers={TAB_COMPANY_HEADER: str(uuid4())})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ACTIVE_COMPANY_CHANGED"
    assert response.headers[ACTIVE_COMPANY_HEADER] == str(company)
    assert handler.calls == []

  async def test_runs_a_write_from_a_tab_that_shows_the_active_company_and_names_that_company_in_the_answer(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    handler = self.register_connect()

    response = await client.post("/extensions/ext/test-ext/connect", json={"foo": "bar"}, headers={TAB_COMPANY_HEADER: str(company)})

    assert response.status_code == 200
    assert response.headers[ACTIVE_COMPANY_HEADER] == str(company)
    assert len(handler.calls) == 1

  async def test_names_the_active_company_in_a_refusal_of_a_gate_too(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    company_id = await join_company(session, user, "member")
    handler = Handler()
    register("test-ext", ApiRouteDefinition(method="GET", path="/admin", handler=handler, require_admin=True))

    response = await client.get("/extensions/ext/test-ext/admin")

    assert response.status_code == 403
    assert response.headers[ACTIVE_COMPANY_HEADER] == str(company_id)
    assert handler.calls == []

  async def test_runs_a_read_from_a_tab_that_shows_another_company_and_names_the_active_company_in_the_answer(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    handler = self.register_connect()

    response = await client.get("/extensions/ext/test-ext/status", headers={TAB_COMPANY_HEADER: str(uuid4())})

    assert response.status_code == 200
    assert response.headers[ACTIVE_COMPANY_HEADER] == str(company)
    assert len(handler.calls) == 1


TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


class TestRequestTrace:
  @pytest.mark.needs_stub("api.common.observability.trace_context.run_request_in_trace")
  async def test_names_a_minted_trace_on_a_refusal_before_any_route_matched(self, client: httpx.AsyncClient, capability: dict[str, Any]) -> None:
    response = await client.get("/extensions/ext/")

    assert response.status_code == 400
    assert re.fullmatch(r"[0-9a-f]{32}", response.headers["x-trace-id"])

  @pytest.mark.needs_stub("api.common.observability.trace_context.run_request_in_trace")
  async def test_runs_the_handler_in_the_trace_of_a_valid_traceparent_header_and_names_it_in_x_trace_id(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]
  ) -> None:
    seen: list[str | None] = []

    async def thing(_request: Request, _ctx: ExtensionContext | None) -> Response:
      seen.append(trace_context.get_trace_id())
      return JSONResponse({"ok": True})

    register("test-ext", ApiRouteDefinition(method="GET", path="/thing", handler=thing))

    response = await client.get("/extensions/ext/test-ext/thing", headers={"traceparent": TRACEPARENT})

    assert response.status_code == 200
    assert seen == [TRACE_ID]
    assert response.headers["x-trace-id"] == TRACE_ID

  @pytest.mark.needs_stub("api.common.observability.trace_context.run_request_in_trace")
  async def test_keeps_the_trace_a_skip_auth_handlers_own_door_named(self, app: FastAPI, capability: dict[str, Any]) -> None:
    inner = "a" * 32
    outer: list[str | None] = []

    async def mcp(_request: Request, _ctx: ExtensionContext | None) -> Response:
      outer.append(trace_context.get_trace_id())

      async def answer() -> Response:
        return JSONResponse({"ok": True})

      response = await trace_context.run_with_trace(inner, answer)
      response.headers["X-Trace-Id"] = inner
      return response

    register("mcp-like", ApiRouteDefinition(method="POST", path="/mcp", handler=mcp, skip_auth=True))

    response = await anonymous(app, "POST", "/extensions/ext/mcp-like/mcp", json={}, headers={"traceparent": TRACEPARENT})

    assert outer == [TRACE_ID]
    assert response.headers["x-trace-id"] == inner


class TestDeclaredRoleGates:
  @staticmethod
  def register_write(**route: Any) -> None:
    register("test-ext", ApiRouteDefinition(method="POST", path="/write", **route))

  @pytest.mark.needs_stub("api.auth.invoicer_role.is_invoicer_role")
  async def test_refuses_the_invoicing_only_role_on_any_route_before_the_handler_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "invoicer")
    handler = Handler()
    self.register_write(handler=handler)

    response = await client.post("/extensions/ext/test-ext/write", json={})

    assert response.status_code == 403
    assert "INVOICER_ROUTE_NOT_ALLOWED" in response.text
    assert handler.calls == []

  async def test_refuses_a_viewer_on_a_require_write_route_before_the_handler_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "viewer")
    handler = Handler()
    self.register_write(handler=handler, require_write=True)

    response = await client.post("/extensions/ext/test-ext/write", json={})

    assert response.status_code == 403
    error = response.json()["error"]
    assert (error["code"], error["details"]) == ("FORBIDDEN", {"code": "ROLE_READ_ONLY"})
    assert "läsbehörighet" in error["message"]
    assert handler.calls == []

  async def test_dispatches_a_require_write_route_for_a_writer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "member")
    handler = Handler(JSONResponse({"ok": True}))
    self.register_write(handler=handler, require_write=True)

    response = await client.post("/extensions/ext/test-ext/write", json={})

    assert response.status_code == 200
    assert len(handler.calls) == 1
    ctx = handler.calls[0][1]
    assert ctx is not None and ctx.user_id == str(user.id)

  async def test_refuses_a_non_admin_on_a_require_admin_route_with_the_forbidden_envelope(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await join_company(session, user, "member")
    write_checks: list[Any] = []
    monkeypatch.setattr(endpoints.auth_service, "require_write_permission", lambda *a, **k: write_checks.append(a))
    handler = Handler()
    self.register_write(handler=handler, require_admin=True)

    response = await client.post("/extensions/ext/test-ext/write", json={})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert handler.calls == []
    # require_admin implies require_write: one check, not two.
    assert write_checks == []

  async def test_dispatches_a_require_admin_route_for_an_owner_or_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "admin")
    handler = Handler(JSONResponse({"ok": True}))
    self.register_write(handler=handler, require_admin=True)

    response = await client.post("/extensions/ext/test-ext/write", json={})

    assert response.status_code == 200
    assert len(handler.calls) == 1


class TestDefaultViewerRefusal:
  """A write method refuses viewers unless the route declares viewer_may, so a route that forgets its gate is closed,
  not open. The real write check runs here, against the caller's real membership."""

  @pytest.fixture
  def write_checks(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    original = endpoints.auth_service.require_write_permission

    async def spy(*args: Any, **kwargs: Any) -> Any:
      calls.append(args)
      return await original(*args, **kwargs)

    monkeypatch.setattr(endpoints.auth_service, "require_write_permission", spy)
    return calls

  @staticmethod
  def register_thing(method: str, **route: Any) -> None:
    register("test-ext", ApiRouteDefinition(method=method, path="/thing", **route))  # type: ignore[arg-type]

  @staticmethod
  async def call(client: httpx.AsyncClient, method: str) -> httpx.Response:
    if method == "GET":
      return await client.get("/extensions/ext/test-ext/thing")
    return await client.request(method, "/extensions/ext/test-ext/thing", json={})

  @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
  async def test_refuses_a_viewer_on_an_undeclared_write_route_before_the_handler_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any], method: str
  ) -> None:
    await join_company(session, user, "viewer")
    handler = Handler()
    self.register_thing(method, handler=handler)

    response = await self.call(client, method)

    # The 403 body is require_write_permission's (auth); Accounted's head answers the FORBIDDEN envelope with
    # details.code ROLE_READ_ONLY, which arrives with auth's require-write delta.
    assert response.status_code == 403
    assert handler.calls == []

  async def test_lets_a_member_through_on_an_undeclared_write_route(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "member")
    handler = Handler(JSONResponse({"ok": True}))
    self.register_thing("POST", handler=handler)

    response = await self.call(client, "POST")

    assert response.status_code == 200
    ctx = handler.calls[0][1]
    assert ctx is not None and ctx.user_id == str(user.id)

  async def test_lets_a_viewer_through_on_a_write_route_that_declares_viewer_may(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any], write_checks: list[Any]
  ) -> None:
    await join_company(session, user, "viewer")
    handler = Handler(JSONResponse({"ok": True}))
    self.register_thing("POST", handler=handler, viewer_may=True)

    response = await self.call(client, "POST")

    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert write_checks == []

  async def test_still_refuses_a_viewer_on_a_require_write_route_that_also_says_viewer_may(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "viewer")
    handler = Handler()
    self.register_thing("POST", handler=handler, require_write=True, viewer_may=True)

    response = await self.call(client, "POST")

    assert response.status_code == 403
    assert handler.calls == []

  async def test_runs_no_role_check_on_an_undeclared_get_route_so_a_viewer_reads(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    user: User,
    capability: dict[str, Any],
    write_checks: list[Any],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    await join_company(session, user, "viewer")
    admin_checks: list[Any] = []
    monkeypatch.setattr(endpoints.auth_service, "is_company_admin", lambda *a: admin_checks.append(a))
    handler = Handler(JSONResponse({"ok": True}))
    self.register_thing("GET", handler=handler)

    response = await self.call(client, "GET")

    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert write_checks == []
    assert admin_checks == []

  async def test_dispatches_a_skip_auth_write_route_without_a_session_or_a_role_check(
    self, app: FastAPI, capability: dict[str, Any], write_checks: list[Any], resolver_calls: list[Any]
  ) -> None:
    handler = Handler(JSONResponse({"received": True}))
    self.register_thing("POST", handler=handler, skip_auth=True)

    response = await anonymous(app, "POST", "/extensions/ext/test-ext/thing", json={})

    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert resolver_calls == []
    assert write_checks == []

  async def test_dispatches_a_skip_company_context_write_route_without_a_role_check(
    self, client: httpx.AsyncClient, capability: dict[str, Any], write_checks: list[Any], resolver_calls: list[Any]
  ) -> None:
    handler = Handler(JSONResponse({"ok": True}))
    self.register_thing("POST", handler=handler, skip_company_context=True)

    response = await self.call(client, "POST")

    assert response.status_code == 200
    assert len(handler.calls) == 1
    assert resolver_calls == []
    assert write_checks == []


@pytest.fixture
def resolver_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """The dispatcher's active-company resolutions, the resolver itself left in place."""
  calls: list[Any] = []
  original = endpoints.get_active_company_id

  async def spy(*args: Any) -> Any:
    calls.append(args)
    return await original(*args)

  monkeypatch.setattr(endpoints, "get_active_company_id", spy)
  return calls


async def company_probe(_request: Request, ctx: ExtensionContext | None) -> Response:
  return JSONResponse({"companyId": ctx.company_id if ctx else None})


# The resolver failing as it did in production (tests/fixtures/company-resolver-failures.ts): each is a query that got
# no answer, which get_active_company_id raises as CompanyContextError('resolution_failed').
RESOLVER_FAILURES = [
  ("a fetch that got no answer", "TypeError: fetch failed"),
  ("a Cloudflare error page in place of JSON", "<!DOCTYPE html>\n<html><head><title>Script not found | Cloudflare</title></head></html>"),
  ("a gateway 502 page", "<html>\r\n<head><title>502 Bad Gateway</title></head>\r\n</html>"),
  ("PostgREST without its schema cache", "Could not query the database for the schema cache. Retrying."),
]


class TestCompanyResolution:
  """Port of route.company-resolution.test.ts: the dispatcher answers as a core route does."""

  async def test_answers_401_and_resolves_nothing_for_a_caller_who_is_not_signed_in(
    self, app: FastAPI, capability: dict[str, Any], resolver_calls: list[Any]
  ) -> None:
    register("probe-ext", ApiRouteDefinition(method="GET", path="/status", handler=company_probe))

    response = await anonymous(app, "GET", "/extensions/ext/probe-ext/status")

    assert response.status_code == 401
    assert resolver_calls == []

  async def test_runs_the_handler_in_the_company_the_resolver_answered(self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any]) -> None:
    register("probe-ext", ApiRouteDefinition(method="GET", path="/status", handler=company_probe))

    response = await client.get("/extensions/ext/probe-ext/status")

    assert response.status_code == 200
    assert response.json() == {"companyId": str(company)}

  async def test_answers_company_context_missing_400_as_a_core_route_does_to_a_user_who_has_no_company(
    self, client: httpx.AsyncClient, capability: dict[str, Any]
  ) -> None:
    handler = Handler()
    register("probe-ext", ApiRouteDefinition(method="GET", path="/status", handler=handler))

    response = await client.get("/extensions/ext/probe-ext/status")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "COMPANY_CONTEXT_MISSING"
    assert response.json()["error"]["requestId"].startswith("req_")
    assert handler.calls == []

  @pytest.mark.parametrize(("label", "message"), RESOLVER_FAILURES, ids=[f[0] for f in RESOLVER_FAILURES])
  async def test_answers_transient_error_503_as_a_core_route_does_when_the_resolution_fails(
    self, client: httpx.AsyncClient, company: UUID, capability: dict[str, Any], monkeypatch: pytest.MonkeyPatch, label: str, message: str
  ) -> None:
    resolutions: list[Any] = []

    async def failing(*args: Any, **kwargs: Any) -> Any:
      resolutions.append(args)
      raise OperationalError("SELECT resolve_active_company()", {}, Exception(message))

    monkeypatch.setattr(active_company, "_resolve", failing)
    handler = Handler()
    register("probe-ext", ApiRouteDefinition(method="GET", path="/status", handler=handler))

    response = await client.get("/extensions/ext/probe-ext/status")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TRANSIENT_ERROR"
    assert response.json()["error"]["requestId"].startswith("req_")
    # No other company is tried in its place: the resolver is asked once and the handler never runs.
    assert len(resolutions) == 1
    assert handler.calls == []


class RecordingLog:
  """The dispatcher's logger, recording its info lines (testing writes only error records to the console)."""

  def __init__(self) -> None:
    self.lines: list[tuple[str, dict[str, Any]]] = []

  def child(self, _extra: dict[str, Any]) -> "RecordingLog":
    return self

  def info(self, message: str, ctx: dict[str, Any] | None = None) -> None:
    self.lines.append((message, ctx or {}))

  def warn(self, message: str, ctx: dict[str, Any] | None = None) -> None:
    self.lines.append((message, ctx or {}))

  def error(self, message: str, *_args: Any) -> None:
    self.lines.append((message, {}))

  def completion_lines(self) -> list[dict[str, Any]]:
    return [ctx for message, ctx in self.lines if message == "extension call completed"]


class TestCompletionLog:
  """Port of route.completion-log.test.ts: the dispatcher's completion line for skip_auth routes."""

  @pytest.fixture
  def log(self, monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
    recording = RecordingLog()
    monkeypatch.setattr(endpoints, "dispatcher_log", recording)
    return recording

  @staticmethod
  async def call(app: FastAPI, handler: Any) -> httpx.Response:
    register("probe-ext", ApiRouteDefinition(method="POST", path="/rpc", handler=handler, skip_auth=True))
    return await anonymous(app, "POST", "/extensions/ext/probe-ext/rpc", json={})

  async def test_writes_one_line_with_status_and_duration_when_the_handler_notes_nothing(self, app: FastAPI, log: RecordingLog) -> None:
    async def handler(_request: Request, _ctx: ExtensionContext | None) -> Response:
      return PlainTextResponse("ok")

    response = await self.call(app, handler)

    assert response.status_code == 200
    written = log.completion_lines()
    assert len(written) == 1
    assert written[0]["status"] == 200
    assert isinstance(written[0]["durationMs"], int)

  async def test_carries_the_fields_the_handler_noted_on_the_same_single_line(self, app: FastAPI, log: RecordingLog) -> None:
    async def handler(request: Request, _ctx: ExtensionContext | None) -> Response:
      note_completion_log(request, CompletionLogNote(fields={"mcpMethod": "tools/call", "tool": "gnubok_list_accounts"}))
      note_completion_log(request, CompletionLogNote(fields={"outcome": "error", "errorCode": "VALIDATION_ERROR"}))
      return PlainTextResponse("{}")

    await self.call(app, handler)

    written = log.completion_lines()
    assert len(written) == 1
    assert {k: written[0][k] for k in ("status", "mcpMethod", "tool", "outcome", "errorCode")} == {
      "status": 200,
      "mcpMethod": "tools/call",
      "tool": "gnubok_list_accounts",
      "outcome": "error",
      "errorCode": "VALIDATION_ERROR",
    }

  async def test_writes_no_line_for_a_call_the_handler_marked_quiet(self, app: FastAPI, log: RecordingLog) -> None:
    async def handler(request: Request, _ctx: ExtensionContext | None) -> Response:
      note_completion_log(request, CompletionLogNote(quiet=True))
      return Response(status_code=202)

    await self.call(app, handler)

    assert log.completion_lines() == []

  async def test_still_writes_the_line_when_a_quiet_call_fails_with_a_5xx(self, app: FastAPI, log: RecordingLog) -> None:
    async def handler(request: Request, _ctx: ExtensionContext | None) -> Response:
      note_completion_log(request, CompletionLogNote(quiet=True))
      return PlainTextResponse("boom", status_code=500)

    await self.call(app, handler)

    written = log.completion_lines()
    assert len(written) == 1
    assert written[0]["status"] == 500


class TestPermissionShadow:
  """Port of route.shadow.test.ts: the dispatcher tells the shadow what its role gates did, and the answer is the
  same with the shadow off and on. The writer is replaced (as the TS mocked shadow-writer.ts): where the gate and
  decide() agree nothing is written."""

  @staticmethod
  def snapshot(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, re.sub(r"req_[0-9a-f-]{36}", "req_X", response.text)

  @pytest.fixture
  def written(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    rows: list[Any] = []

    async def insert_shadow_row(row: Any) -> None:
      rows.append(row)

    reset_permission_shadow_for_tests()
    monkeypatch.setattr(shadow_writer, "insert_shadow_row", insert_shadow_row)
    return rows

  async def call_off_then_on(self, client: httpx.AsyncClient, url: str, written: list[Any], monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    monkeypatch.setattr(endpoints.settings, "PERMISSIONS_SHADOW", "off")
    off = self.snapshot(await client.post(url))
    await asyncio.sleep(0)
    assert written == []
    monkeypatch.setattr(endpoints.settings, "PERMISSIONS_SHADOW", "")
    on = self.snapshot(await client.post(url))
    for _ in range(3):
      await asyncio.sleep(0)
    return off, on

  async def test_refuses_a_viewer_on_an_ungated_write_route_by_default_where_decide_agrees_and_answers_the_same(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    user: User,
    capability: dict[str, Any],
    written: list[Any],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    await join_company(session, user, "viewer")
    register("cloud-backup", ApiRouteDefinition(method="POST", path="/connect", handler=Handler(JSONResponse({"data": {"ok": True}}))))

    off, on = await self.call_off_then_on(client, "/extensions/ext/cloud-backup/connect", written, monkeypatch)

    assert on == off
    assert on[0] == 403
    assert written == []

  async def test_logs_nothing_where_the_gate_and_decide_agree_and_answers_the_same(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    user: User,
    capability: dict[str, Any],
    written: list[Any],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    await join_company(session, user, "viewer")
    register("cloud-backup", ApiRouteDefinition(method="POST", path="/sync", handler=Handler(JSONResponse({"data": {}})), require_write=True))

    off, on = await self.call_off_then_on(client, "/extensions/ext/cloud-backup/sync", written, monkeypatch)

    assert on == off
    assert on[0] == 403
    assert written == []

  async def test_tells_the_shadow_the_door_the_role_and_what_the_gate_did(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    user: User,
    capability: dict[str, Any],
    written: list[Any],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    # Beyond the TS: the dispatcher hands the shadow the door, the role the resolution read and what its gate did.
    await join_company(session, user, "member")
    seen: list[Any] = []
    monkeypatch.setattr(endpoints, "session_shadow", lambda **kw: lambda today: seen.append((kw["door"], kw["role"], today)))
    register("cloud-backup", ApiRouteDefinition(method="POST", path="/admin", handler=Handler(JSONResponse({"data": {}})), require_admin=True))

    response = await client.post("/extensions/ext/cloud-backup/admin")

    assert response.status_code == 403
    assert [(door, role, today.outcome, today.code, today.by) for door, role, today in seen] == [
      ("ext:cloud-backup/admin", "member", "deny", "ADMIN_REQUIRED", "gate")
    ]


class TestOwnerValues:
  """The header names the dispatcher stamps and reads (tenancy's tab-guard.ts)."""

  async def test_header_names_are_accounteds(self) -> None:
    assert (TAB_COMPANY_HEADER, ACTIVE_COMPANY_HEADER) == ("x-tab-company-id", "x-active-company-id")


class TestPackageStartGate:
  """The dispatcher's package start door (route.ts: startPackageForKey, packageStartRefusal), which Accounted's tests
  left untested: a route that starts new work in a package the company switched off is refused before the handler."""

  async def test_refuses_a_start_route_while_its_package_is_off_and_names_the_package(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    company_id = await join_company(session, user, "owner")
    await session.execute(
      text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, 'package:bank', false)"), {"c": company_id}
    )
    handler = Handler()
    register("enable-banking", ApiRouteDefinition(method="POST", path="/connect", handler=handler))

    response = await client.post("/extensions/ext/enable-banking/connect")

    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["details"]["package_id"], error["details"]["reason"]) == ("PACKAGE_OFF", "bank", "turned_off_by_company")
    assert response.headers[ACTIVE_COMPANY_HEADER] == str(company_id)
    assert handler.calls == []

  async def test_lets_a_start_route_through_while_its_package_is_on(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, capability: dict[str, Any]
  ) -> None:
    await join_company(session, user, "owner")
    handler = Handler()
    register("enable-banking", ApiRouteDefinition(method="POST", path="/connect", handler=handler))

    response = await client.post("/extensions/ext/enable-banking/connect")

    assert response.status_code == 200
    assert len(handler.calls) == 1
