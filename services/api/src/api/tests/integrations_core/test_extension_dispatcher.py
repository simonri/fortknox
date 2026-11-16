"""Port of src/app/api/extensions/ext/[...path]/__tests__/route.test.ts (10 cases), plus cases for the dispatcher
branches the TS file left untested (feature flag, misconfiguration, path params, skip_company_context, the
request-id envelope).

Accounted mocked the Supabase client, the company context, the context factory, the MFA predicates, the capability
check and the capability resolver. Here requests run through the real route against the migrated database; the MFA
outcome, the capability check and the capability resolver are still replaced where a case forces them, as vi.mock
forced them.

The X-Request-Id header the dispatcher sets is overwritten by the app's RequestContextMiddleware (FOLLOWUPS), so the
cases read the dispatcher's request id from the context and the error envelope, not from the header.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.auth import require_auth as require_auth_module
from api.auth.session_gate import api_session_gate
from api.common.js_json import js_stringify
from api.common.route_context import request_user
from api.integrations import endpoints
from api.integrations.registry import extension_registry
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from sqlalchemy import text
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

  async def test_skip_auth_with_skip_company_context_is_a_500_misconfiguration(self, client: httpx.AsyncClient, capability: dict[str, Any]) -> None:
    handler = Handler()
    register("test-ext", ApiRouteDefinition(method="GET", path="/x", handler=handler, skip_auth=True, skip_company_context=True))

    response = await client.get("/extensions/ext/test-ext/x")

    assert response.status_code == 500
    assert response.json() == {"error": "Route misconfigured"}
    assert handler.calls == []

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
