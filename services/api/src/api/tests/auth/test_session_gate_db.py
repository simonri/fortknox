"""The session gate's database lookups (api.auth.session_gate.DatabaseProxyDeps) on real Postgres, and its two
adapters: the API dependency in front of the internal routes and POST /auth/session-gate.

These stand in for the PostgREST queries middleware.test.ts mocked (the byrå membership and brand domains, the
canonical-homed company, the client-of-a-brand-team lookup, the bankid_enrichment row, the active-company write-back).
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth import session_gate
from api.auth.session_gate import DatabaseProxyDeps, accounted_api_path
from api.common.port_stub import PortStub
from api.companies import service as companies
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.integrity.test_pg_brands import insert_brand, insert_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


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


class TestAdapters:
  async def test_the_api_gate_leaves_the_public_probes_to_themselves_without_a_query(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_user(*_args: Any) -> None:
      raise AssertionError("the probe path needs no user row")

    monkeypatch.setattr(session_gate, "gate_user", no_user)
    assert (await client.get("/health")).status_code in (200, 503)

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

  async def test_the_page_gate_refuses_a_url_that_is_not_absolute_http(self, client: httpx.AsyncClient) -> None:
    for body in ({"url": "/settings/tax"}, {"url": "javascript:alert(1)"}, {"nope": 1}):
      assert (await client.post("/auth/session-gate", json=body)).status_code == 400
