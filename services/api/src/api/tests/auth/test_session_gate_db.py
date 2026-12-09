"""The session gate's database lookups (api.auth.session_gate.DatabaseProxyDeps) on real Postgres, and its two
adapters: the API dependency in front of the internal routes and POST /auth/session-gate.

These stand in for the PostgREST queries middleware.test.ts mocked (the byrå membership and brand domains, the
canonical-homed company, the client-of-a-brand-team lookup, the bankid_enrichment row, the active-company write-back).
"""

import asyncio
import csv
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth import session_gate
from api.auth.mfa_gate import ACCOUNTED_PUBLIC_V1_SEGMENTS, api_path_skips_mfa_gate, api_path_skips_mfa_gate_internal
from api.auth.session_gate import DatabaseProxyDeps, accounted_api_path
from api.auth.session_timeout import api_request_skips_session_timeout
from api.common.port_stub import PortStub
from api.companies import service as companies
from api.settings import Environment, settings
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.integrity.test_pg_brands import insert_brand, insert_team
from api.tests.port_manifest import pending_repin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PORT = Path(__file__).resolve().parents[6] / "docs" / "port"


async def team_of(session: AsyncSession, company_id: UUID) -> UUID | None:
  return (await session.execute(text("SELECT team_id FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()


class TestByraLookups:
  async def test_a_byra_team_member_is_one_and_a_personal_team_member_is_not(self, session: AsyncSession) -> None:
    byra_user, personal_user = await insert_user(session), await insert_user(session)
    await insert_team(session, byra_user, kind="byra")
    await insert_team(session, personal_user, kind="personal")
    deps = DatabaseProxyDeps(session)
    assert await deps.is_byra_member(str(byra_user)) is True
    assert await deps.is_byra_member(str(personal_user)) is False

  async def test_brand_domains_of_the_users_byra_teams(self, session: AsyncSession) -> None:
    branded, brandless = await insert_user(session), await insert_user(session)
    await insert_brand(session, await insert_team(session, branded), domain="brand-b.accounted.se")
    await insert_team(session, brandless)
    deps = DatabaseProxyDeps(session)
    assert await deps.byra_brand_domains(str(branded)) == ["brand-b.accounted.se"]
    assert await deps.byra_brand_domains(str(brandless)) == []

  async def test_a_company_without_a_branded_team_is_canonical_homed(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    owner = await insert_user(session)
    branded_team = await insert_team(session, owner)
    await insert_brand(session, branded_team)
    branded_company = await insert_company(session, owner, team_id=branded_team)
    await insert_company_member(session, branded_company, user, role="member")
    deps = DatabaseProxyDeps(session)
    assert await deps.has_canonical_homed_company(str(user)) is False

    brandless_team = await insert_team(session, owner, name="Utan varumärke")
    personal = await insert_company(session, owner, team_id=brandless_team)
    await insert_company_member(session, personal, user, role="member")
    assert await deps.has_canonical_homed_company(str(user)) is True

  async def test_a_client_of_the_brand_team_is_found_and_a_stranger_is_not(self, session: AsyncSession) -> None:
    owner, client, stranger = await insert_user(session), await insert_user(session), await insert_user(session)
    team = await insert_team(session, owner)
    company = await insert_company(session, owner, team_id=team)
    await insert_company_member(session, company, client, role="member")
    deps = DatabaseProxyDeps(session)
    assert await deps.has_company_under_team(str(client), str(team)) is True
    assert await deps.has_company_under_team(str(stranger), str(team)) is False

  async def test_bankid_enrichment_row(self, session: AsyncSession) -> None:
    enriched, plain = await insert_user(session), await insert_user(session)
    await session.execute(text("INSERT INTO bankid_enrichment (user_id) VALUES (:u)"), {"u": enriched})
    deps = DatabaseProxyDeps(session)
    assert await deps.has_bankid_enrichment(str(enriched)) is True
    assert await deps.has_bankid_enrichment(str(plain)) is False

  async def test_a_failed_lookup_reads_as_unknown_and_leaves_the_transaction_usable(self, session: AsyncSession) -> None:
    deps = DatabaseProxyDeps(session)
    assert await deps.has_company_under_team("not-a-uuid", str(uuid4())) is None
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


class TestCompanyResolution:
  async def test_writes_a_fallback_answer_back_to_user_preferences(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    user = await insert_user(session)
    company = await insert_company(session, user)
    await insert_company_member(session, company, user)

    async def resolve(_session: AsyncSession) -> companies.ActiveCompany:
      return companies.ActiveCompany(company_id=company, locale="en", used_fallback=True)

    monkeypatch.setattr(companies, "is_multi_user_enforced", lambda: False)
    monkeypatch.setattr(companies, "resolve_active_company", resolve)
    resolved = await DatabaseProxyDeps(session).resolve_company(str(user))
    assert (resolved.company_id, resolved.locale, resolved.degraded) == (str(company), "en", False)
    stored = await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user})
    assert stored.scalar_one() == company

  async def test_uses_the_gated_resolution_while_the_seat_gate_is_armed(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def gated(_session: AsyncSession, grace_days: int) -> companies.GatedActiveCompany:
      calls.append(grace_days)
      return companies.GatedActiveCompany(company_id=None, locale=None, used_fallback=False, has_locked_membership=True)

    monkeypatch.setattr(companies, "is_multi_user_enforced", lambda: True)
    monkeypatch.setattr(companies, "resolve_active_company_gated", gated)
    resolved = await DatabaseProxyDeps(session).resolve_company(str(uuid4()))
    assert calls == [20]
    assert (resolved.company_id, resolved.degraded) == (None, False)

  @pytest.mark.parametrize("outcome", ["raises", "no_row"])
  async def test_a_failed_or_empty_resolution_degrades(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    async def resolve(_session: AsyncSession) -> Any:
      if outcome == "raises":
        raise ConnectionError("connection reset")
      return None

    monkeypatch.setattr(companies, "is_multi_user_enforced", lambda: False)
    monkeypatch.setattr(companies, "resolve_active_company", resolve)
    resolved = await DatabaseProxyDeps(session).resolve_company(str(uuid4()))
    assert (resolved.company_id, resolved.locale, resolved.degraded) == (None, None, True)

  async def test_never_masks_an_unported_owner_stub(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stub(_session: AsyncSession) -> None:
      raise PortStub("function:resolve_active_company")

    monkeypatch.setattr(companies, "is_multi_user_enforced", lambda: False)
    monkeypatch.setattr(companies, "resolve_active_company", stub)
    with pytest.raises(PortStub):
      await DatabaseProxyDeps(session).resolve_company(str(uuid4()))


class TestAccountedApiPath:
  def test_spells_fortknox_paths_as_accounted_did(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MCP_RESOURCE_URL", "http://localhost:8100/mcp")
    assert accounted_api_path("/invoices") == "/api/invoices"
    assert accounted_api_path("/v1/companies/c1/invoices") == "/api/v1/companies/c1/invoices"
    assert accounted_api_path("/api/v1/companies/c1/invoices") == "/api/v1/companies/c1/invoices"
    assert accounted_api_path("/mcp") == "/api/extensions/ext/mcp-server/mcp"
    assert accounted_api_path("/mcp-connector/x") == "/api/mcp-connector/x"

  def test_spells_fortknox_own_v1_routes_as_internal_web_session_paths(self) -> None:
    # /v1/auth/me (GET, and PATCH which writes the timezone) and /v1/mcp-connector are the web token's routes, not
    # Accounted's API-key surface: the session timeout and the MFA gate apply to them, except that GET /api/auth/me is
    # one of f55bc8614's AAL1 session routes (api-mfa-gate.ts), which pass the MFA gate. Accounted's route was a
    # GET-only read, so the PATCH that writes the timezone stays gated.
    assert accounted_api_path("/v1/auth/me") == "/api/auth/me"
    assert accounted_api_path("/v1/mcp-connector") == "/api/mcp-connector"
    assert accounted_api_path("/v1/health") == "/api/v1/health"
    assert accounted_api_path("/v1/openapi.json") == "/api/v1/openapi.json"
    assert accounted_api_path("/v1/webhook-deliveries/x") == "/api/v1/webhook-deliveries/x"
    assert api_request_skips_session_timeout(accounted_api_path("/v1/auth/me"), True) is False
    assert api_path_skips_mfa_gate(accounted_api_path("/v1/auth/me"), True) is True
    assert api_path_skips_mfa_gate_internal("/v1/auth/me", True) is True
    assert api_path_skips_mfa_gate_internal("/v1/auth/me", True, "GET") is True
    assert api_path_skips_mfa_gate_internal("/v1/auth/me", True, "PATCH") is False
    assert api_path_skips_mfa_gate_internal("/v1/mcp-connector", True) is False
    assert api_path_skips_mfa_gate_internal("/v1/companies/c1/invoices", True) is True
    assert accounted_api_path("/v1/api-key") == "/api/v1/api-key"
    assert accounted_api_path("/v1/byra/tasks") == "/api/v1/byra/tasks"
    assert api_path_skips_mfa_gate_internal("/v1/api-key", True) is True
    assert api_path_skips_mfa_gate_internal("/v1/byra/tasks", True) is True

  def test_the_public_v1_segments_are_exactly_accounteds_public_api(self) -> None:
    # A segment the last re-pin added joins the set in auth's delta chunk.
    pending = pending_repin("routes")
    with (PORT / "manifest" / "routes.csv").open(newline="") as f:
      public = {row["url"].split("/")[3] for row in csv.DictReader(f) if row["public_v1"] == "yes" and row["file"] not in pending}
    assert public == ACCOUNTED_PUBLIC_V1_SEGMENTS


class TestPasswordLookup:
  async def test_reads_users_has_password(self, session: AsyncSession) -> None:
    user = await insert_user(session)
    deps = DatabaseProxyDeps(session)
    assert await deps.has_set_password(str(user)) is False
    await session.execute(text("UPDATE users SET has_password = true WHERE id = :u"), {"u": user})
    assert await deps.has_set_password(str(user)) is True

  async def test_no_row_or_a_failed_read_is_unknown(self, session: AsyncSession) -> None:
    deps = DatabaseProxyDeps(session)
    assert await deps.has_set_password(str(uuid4())) is None
    assert await deps.has_set_password("not-a-uuid") is None
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


class TestAdapters:
  async def test_the_api_gate_leaves_the_public_probes_to_themselves_without_a_query(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_user(*_args: Any) -> None:
      raise AssertionError("the probe path needs no user row")

    monkeypatch.setattr(session_gate, "gate_user", no_user)
    assert (await client.get("/health")).status_code in (200, 503)

  @pytest.mark.parametrize(("method", "path"), [("GET", "/version"), ("GET", "/health"), ("POST", "/log")])
  async def test_the_public_probes_and_the_log_sink_get_no_account_lookups_and_no_cookie_writes(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch, method: str, path: str
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user
    from api.users.service import user_service

    lookups: list[str] = []

    async def is_anonymized_sub(*_args: Any) -> bool:
      lookups.append("is_anonymized_sub")
      return False

    async def get_or_create_by_sub(*_args: Any, **_kwargs: Any) -> Any:
      lookups.append("get_or_create_by_sub")
      return user

    # Both branches that would otherwise look the account up are live: the session timeout applies to every
    # session, and an aal1 session of an enrolled user is one the MFA gate could refuse.
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "gate-test-secret")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
    monkeypatch.setattr(settings, "SESSION_TIMEOUT_FORCE_ALL", "true")
    monkeypatch.setattr(settings, "ENV", Environment.testing)
    monkeypatch.setattr(user_service, "is_anonymized_sub", is_anonymized_sub)
    monkeypatch.setattr(user_service, "get_or_create_by_sub", get_or_create_by_sub)
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(
      sub=user.auth0_sub, email=user.email, session_id="session-probe", aal="aal1", has_verified_factor=True
    )
    try:
      res = await client.request(
        method,
        path,
        headers={"Authorization": "Bearer web-token", "Cookie": "gnubok-auth-method=bankid"},
        json={"level": "info", "message": "probe"} if method == "POST" else None,
      )
    finally:
      app.dependency_overrides[request_user] = previous
    assert res.status_code not in (401, 403), res.text
    assert lookups == []
    assert [v for k, v in res.headers.multi_items() if k == "set-cookie"] == []
    # The gate still ran: outside production its timing travels as a header, as Accounted's outer updateSession set it.
    assert "x-proxy-timing" in res.headers

  async def test_an_expired_web_session_gets_the_gates_401_through_a_real_route(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.auth.session_timeout import create_session_timeout_state, now_ms, session_timeout_store, sign_session_timeout_state
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "gate-test-secret")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
    now = now_ms()
    state = create_session_timeout_state(user_id=str(user.id), session_id="session-1", method="password", auto_logout=True, now=now - 60_000)
    await session_timeout_store.set(str(user.id), "session-1", sign_session_timeout_state(state) or "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, session_id="session-1", aal="aal1")
    try:
      res = await client.get("/user/preferences")
    finally:
      app.dependency_overrides[request_user] = previous
      await session_timeout_store.clear_user(str(user.id))
    assert res.status_code == 401
    assert res.headers["x-session-timeout-reason"] == "absolute"
    assert res.headers["cache-control"] == "no-store"
    assert res.json() == {
      "error": {
        "code": "SESSION_EXPIRED",
        "message": "Sessionen har upphört av säkerhetsskäl.",
        "message_en": "The session expired for security reasons.",
        "reason": "absolute",
      }
    }

  @staticmethod
  def assert_clears_the_hint(res: httpx.Response) -> None:
    cookies = [v for k, v in res.headers.multi_items() if k == "set-cookie"]
    hint = [c for c in cookies if c.startswith("gnubok-auth-method=")]
    assert len(hint) == 1, cookies
    attrs = [a.strip().lower() for a in hint[0].split(";")]
    assert attrs[0] in ("gnubok-auth-method=", 'gnubok-auth-method=""')
    assert "max-age=0" in attrs
    assert "path=/" in attrs
    assert "samesite=lax" in attrs

  async def test_a_request_that_mints_a_session_state_clears_the_auth_method_hint(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.auth.session_timeout import session_timeout_store
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "gate-test-secret")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
    await session_timeout_store.clear_user(str(user.id))
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, session_id="session-mint", aal="aal1")
    try:
      res = await client.get("/user/preferences", headers={"Cookie": "gnubok-auth-method=bankid"})
      minted = await session_timeout_store.get(str(user.id), "session-mint")
    finally:
      app.dependency_overrides[request_user] = previous
      await session_timeout_store.clear_user(str(user.id))
    assert res.status_code < 400, res.text
    assert minted
    self.assert_clears_the_hint(res)

  async def test_the_session_timeout_401_clears_the_auth_method_hint(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.auth.session_timeout import create_session_timeout_state, now_ms, session_timeout_store, sign_session_timeout_state
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "gate-test-secret")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
    state = create_session_timeout_state(user_id=str(user.id), session_id="session-1", method="password", auto_logout=True, now=now_ms() - 60_000)
    await session_timeout_store.set(str(user.id), "session-1", sign_session_timeout_state(state) or "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, session_id="session-1", aal="aal1")
    try:
      res = await client.get("/user/preferences", headers={"Cookie": "gnubok-auth-method=password"})
    finally:
      app.dependency_overrides[request_user] = previous
      await session_timeout_store.clear_user(str(user.id))
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "SESSION_EXPIRED"
    self.assert_clears_the_hint(res)

  async def test_an_anonymous_callers_route_401_still_clears_the_auth_method_hint(self, client: httpx.AsyncClient, app: Any) -> None:
    from api.common.route_context import request_user

    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: None
    try:
      res = await client.get("/user/preferences", headers={"Cookie": "gnubok-auth-method=password"})
    finally:
      app.dependency_overrides[request_user] = previous
    assert res.status_code == 401
    self.assert_clears_the_hint(res)

  async def test_a_request_without_the_hint_cookie_gets_no_cookie_write(self, client: httpx.AsyncClient, app: Any, user: Any) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user

    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal="aal1")
    try:
      res = await client.get("/user/preferences")
    finally:
      app.dependency_overrides[request_user] = previous
    assert "gnubok-auth-method" not in res.headers.get("set-cookie", "")

  @pytest.mark.parametrize("signed_in", [True, False])
  async def test_a_routes_own_response_carries_x_proxy_timing_outside_production(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch, signed_in: bool
  ) -> None:
    # Accounted's updateSession set X-Proxy-Timing on NextResponse.next(), which Next merged into every /api
    # response outside production; /user/preferences answers with its own JSONResponse (200) or raises (401).
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "ENV", Environment.testing)
    monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = (lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal="aal1")) if signed_in else (lambda: None)
    try:
      res = await client.get("/user/preferences")
    finally:
      app.dependency_overrides[request_user] = previous
    assert res.status_code == (200 if signed_in else 401), res.text
    assert res.headers.get("x-proxy-timing"), dict(res.headers)

  async def test_x_proxy_timing_stays_off_in_production(self, client: httpx.AsyncClient, app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "ENV", Environment.production)
    monkeypatch.setattr(settings, "EXPOSE_TIMING_HEADERS", "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: None
    try:
      res = await client.get("/user/preferences")
    finally:
      app.dependency_overrides[request_user] = previous
    assert "x-proxy-timing" not in res.headers

  async def test_the_body_size_limits_413_carries_the_proxy_csp(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from api import middlewares

    monkeypatch.setattr(middlewares, "MAX_BODY_BYTES", 8)
    res = await client.post("/account/password", content=b"x" * 64, headers={"Content-Type": "application/json"})
    assert res.status_code == 413
    assert res.json()["error"] == "PayloadTooLarge"
    assert "'nonce-" in res.headers["content-security-policy"]

  async def test_an_aal1_session_of_an_enrolled_user_gets_the_gates_swedish_403_through_a_real_route(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal="aal1", has_verified_factor=True)
    try:
      refused = await client.get("/user/preferences")
      # The AAL1 escape hatch (/api/account/*) is not gated.
      hatch = await client.post("/account/password", json={})
    finally:
      app.dependency_overrides[request_user] = previous
    assert refused.status_code == 403
    assert refused.json() == {"error": "MFA-verifiering krävs."}
    assert hatch.json() != {"error": "MFA-verifiering krävs."}

  async def test_the_page_gate_bounces_an_anonymous_navigation_to_login(self, client: httpx.AsyncClient, app: Any) -> None:
    from api.common.route_context import request_user

    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: None
    try:
      res = await client.post("/auth/session-gate", json={"url": "https://app.fortknox.example/settings/tax?tab=1"})
    finally:
      app.dependency_overrides[request_user] = previous
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    data = res.json()["data"]
    assert data["status"] == 307
    assert data["location"] == "https://app.fortknox.example/login?next=%2Fsettings%2Ftax%3Ftab%3D1"

  async def test_the_page_gate_names_a_session_that_has_ended(self, client: httpx.AsyncClient, app: Any) -> None:
    """The gate request's own bearer is the session the navigation brings: refused by the token check (no user), it
    is a session that has ended, and /login says so."""
    from api.common.route_context import request_user

    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: None
    try:
      res = await client.post(
        "/auth/session-gate", json={"url": "https://app.fortknox.example/settings/tax?tab=1"}, headers={"Authorization": "Bearer expired-token"}
      )
    finally:
      app.dependency_overrides[request_user] = previous
    assert res.json()["data"]["location"] == "https://app.fortknox.example/login?next=%2Fsettings%2Ftax%3Ftab%3D1&reason=ended"

  async def test_the_page_gate_refuses_a_url_that_is_not_absolute_http(self, client: httpx.AsyncClient) -> None:
    for body in ({"url": "/settings/tax"}, {"url": "javascript:alert(1)"}, {"nope": 1}):
      assert (await client.post("/auth/session-gate", json=body)).status_code == 400

  async def test_fortknox_own_v1_routes_get_the_session_timeout_401(
    self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.auth.session_timeout import create_session_timeout_state, now_ms, session_timeout_store, sign_session_timeout_state
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_TIMEOUT_SECRET", "gate-test-secret")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "30000")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "60000")
    state = create_session_timeout_state(user_id=str(user.id), session_id="session-1", method="password", auto_logout=True, now=now_ms() - 60_000)
    await session_timeout_store.set(str(user.id), "session-1", sign_session_timeout_state(state) or "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, session_id="session-1", aal="aal1")
    try:
      # The web app always sends its bearer token: the header must not make /v1/auth/me an API-key surface.
      res = await client.patch("/v1/auth/me", json={"timezone": "Europe/Stockholm"}, headers={"Authorization": "Bearer web-token"})
    finally:
      app.dependency_overrides[request_user] = previous
      await session_timeout_store.clear_user(str(user.id))
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "SESSION_EXPIRED"

  async def test_fortknox_own_v1_routes_get_the_mfa_403(self, client: httpx.AsyncClient, app: Any, user: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal="aal1", has_verified_factor=True)
    try:
      me = await client.get("/v1/auth/me", headers={"Authorization": "Bearer web-token"})
      me_write = await client.patch("/v1/auth/me", json={"timezone": "Europe/Stockholm"}, headers={"Authorization": "Bearer web-token"})
      connector = await client.get("/v1/mcp-connector", headers={"Authorization": "Bearer web-token"})
    finally:
      app.dependency_overrides[request_user] = previous
    # GET /api/auth/me is an AAL1 session route at f55bc8614 (api-mfa-gate.ts); the timezone write and the connector
    # stay gated.
    assert me.status_code == 200
    assert (me_write.status_code, me_write.json()) == (403, {"error": "MFA-verifiering krävs."})
    assert (connector.status_code, connector.json()) == (403, {"error": "MFA-verifiering krävs."})

  async def test_an_erased_account_gets_the_routes_401_not_the_gates_403(
    self, client: httpx.AsyncClient, app: Any, session: AsyncSession, user: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user

    # The session-timeout branch does not apply (timeouts off), so only the MFA branch could answer.
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "0")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "0")
    await session.execute(text("UPDATE profiles SET anonymized_at = now() WHERE id = :u"), {"u": user.id})
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal="aal1", has_verified_factor=True)
    try:
      res = await client.get("/user/preferences")
    finally:
      app.dependency_overrides[request_user] = previous
    assert res.status_code == 401


class TestAuthTiming:
  """authMs times the account lookups that stand in for Accounted's getUser() (the token is verified before the
  gate's adapters run)."""

  @pytest.fixture
  def slow_account_lookups(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.users.service import user_service

    original = user_service.is_anonymized_sub

    async def slow(session: AsyncSession, sub: str) -> bool:
      await asyncio.sleep(0.03)
      return await original(session, sub)

    monkeypatch.setattr(user_service, "is_anonymized_sub", slow)

  @staticmethod
  def completed(logs: list[dict[str, Any]]) -> dict[str, Any]:
    lines = [entry for entry in logs if entry.get("event") == "proxy completed"]
    assert len(lines) == 1
    return lines[0]

  async def test_the_page_gate_records_auth_ms(self, client: httpx.AsyncClient, user: Any, slow_account_lookups: None) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
      # A signed-in user on /login is sent on before any company lookup (tenancy's resolution is still a stub).
      res = await client.post("/auth/session-gate", json={"url": "https://app.fortknox.example/login"})
    assert res.json()["data"]["status"] == 307
    line = self.completed(logs)
    assert line["authMs"] >= 20
    assert line["totalMs"] >= line["authMs"]

  async def test_the_api_gate_records_auth_ms(
    self, client: httpx.AsyncClient, app: Any, user: Any, slow_account_lookups: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user
    from structlog.testing import capture_logs

    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_MS", "0")
    monkeypatch.setattr(settings, "SESSION_ABSOLUTE_TIMEOUT_MS", "0")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub=user.auth0_sub, email=user.email, aal="aal1", has_verified_factor=False)
    try:
      with capture_logs() as logs:
        # The gate only logs an /api call that brings a web session (the web app's bearer).
        await client.get("/user/preferences", headers={"Authorization": "Bearer web-token"})
    finally:
      app.dependency_overrides[request_user] = previous
    assert self.completed(logs)["authMs"] >= 20
