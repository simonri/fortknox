"""GET /dashboard/context: the server reads of Accounted's src/app/(dashboard)/layout.tsx (web_shell.web.01).

Accounted had no test for the layout. These pin its three shells (no company, a stale active company, the company
dashboard), the byrå team and legacy team fields, the switcher list with company_settings names, the home-domain
partition on a branded host, and the invite-only brand-domain bounce. The values whose owners are not ported yet
(nav flags, extension nav items, the arkiv and agents rollouts) answer Accounted's failure defaults until they land.
"""

from collections.abc import Iterator
from datetime import date
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.companies.branding import clear_brand_cache
from api.companies.branding_config import get_branding
from api.integrations import catalog
from api.integrations import service as integrations_service
from api.models.user import User
from api.tests.tenancy.conftest import make_company, new_team
from api.web_shell import dashboard
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/dashboard/context"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
  clear_brand_cache()
  yield
  clear_brand_cache()


async def insert_brand(session: AsyncSession, team_id: object, domain: str, *, signup_mode: str = "open") -> None:
  await session.execute(
    text("""
      INSERT INTO brands (id, team_id, domain, app_name, brand_color, support_email, signup_mode)
      VALUES (:id, :t, :d, 'Siffra', '#2563eb', 'support@siffra.se', :m)
    """),
    {"id": uuid4(), "t": team_id, "d": domain, "m": signup_mode},
  )


async def set_settings(session: AsyncSession, company_id: object, **values: object) -> None:
  keys = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, {keys}) VALUES (:c, {params}) ON CONFLICT (company_id) DO UPDATE SET {sets}"),
    {"c": company_id, **values},
  )


@pytest.mark.asyncio
class TestDashboardContext:
  async def test_requires_a_signed_in_user(self, app: FastAPI) -> None:
    app.dependency_overrides[request_user] = lambda: None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      res = await anonymous.get(URL)
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_no_company_shell(self, client: httpx.AsyncClient, user: User) -> None:
    res = await client.get(URL)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, no-store"
    body = res.json()
    assert body["shell"] == "no_company"
    assert body["companyId"] is None
    assert body["bounceUrl"] is None
    assert body["user"] == {"id": str(user.id), "email": user.email, "fullName": None, "isAnonymous": False}
    # getExtensionNavItems is build-time in Accounted: every shell gets the enabled workspaces' quick actions.
    assert body["extensionNavItems"] == integrations_service.get_extension_nav_items()
    assert "settingsError" not in body
    assert body["companyContext"] == {
      "company": None,
      "role": None,
      "companies": [],
      "isTeamMember": False,
      "team": None,
      "byraTeam": None,
      "foreignCompanies": [],
      "isSandbox": False,
      "capabilities": [],
      "assistantAvailable": body["assistantAvailable"],
      "trialEndsAt": None,
      "entitlementState": "none",
      "trialExpiredAt": None,
    }

  async def test_byra_member_without_company_gets_the_byra_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    personal = await new_team(session, user, kind="personal", name="Mitt team")
    byra = await new_team(session, user, kind="byra", role="admin", name="Byrån AB")
    body = (await client.get(URL)).json()
    ctx = body["companyContext"]
    assert body["shell"] == "no_company"
    assert ctx["isTeamMember"] is True
    # The no-company branch renders before brands resolve: no cockpitHref.
    assert ctx["byraTeam"] == {"id": str(byra), "name": "Byrån AB", "role": "admin"}
    # The legacy single-team field is the byrå team when there is one.
    assert ctx["team"]["id"] == str(byra)
    assert ctx["team"]["kind"] == "byra"
    assert personal != byra

  async def test_byra_member_role_collapses_to_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await new_team(session, user, kind="byra", role="member")
    body = (await client.get(URL)).json()
    assert body["companyContext"]["byraTeam"]["role"] == "member"

  async def test_company_shell(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await session.execute(text("UPDATE profiles SET full_name = 'Anna Andersson' WHERE id = :u"), {"u": user.id})
    company_id = await make_company(session, user, name="Acme AB")
    await set_settings(session, company_id, company_name="Acme Konsult AB", pays_salaries=True)
    body = (await client.get(URL)).json()
    assert body["shell"] == "company"
    assert body["companyId"] == str(company_id)
    ctx = body["companyContext"]
    # The display name is company_settings.company_name, the switcher row too.
    assert ctx["company"]["name"] == "Acme Konsult AB"
    assert ctx["company"]["entity_type"] == "aktiebolag"
    assert ctx["company"]["pays_salaries"] is True
    assert ctx["role"] == "owner"
    assert [(e["company"]["id"], e["company"]["name"], e["role"]) for e in ctx["companies"]] == [(str(company_id), "Acme Konsult AB", "owner")]
    assert ctx["foreignCompanies"] == []
    assert ctx["lockedCompanyIds"] == []
    assert ctx["isSandbox"] is False
    nav = body["nav"]
    assert nav["companyName"] == "Acme Konsult AB"
    assert nav["entityType"] == "aktiebolag"
    assert nav["paysSalaries"] is True
    assert nav["quotesEnabled"] is True
    assert nav["userName"] == "Anna Andersson"
    assert nav["userEmail"] == user.email
    assert body["activeCompanyHomed"] is True
    assert body["settings"]["company_id"] == str(company_id)
    assert body["seed"] == {"fiscalPeriods": [], "cashAccounts": []}
    assert body["agentIdentity"] == {"displayName": None, "avatarId": None, "isVerified": False}
    assert body["trialDialog"]["initialAcknowledged"] is False
    assert body["analytics"]["user"] == {"userId": str(user.id), "email": user.email, "fullName": "Anna Andersson", "role": "owner"}
    assert body["analytics"]["company"]["name"] == "Acme Konsult AB"

  async def test_company_name_falls_back_to_companies_name(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, name="Bolaget AB")
    await set_settings(session, company_id, company_name=None)
    body = (await client.get(URL)).json()
    assert body["companyContext"]["company"]["name"] == "Bolaget AB"
    # The sidebar's own fallback is "Min verksamhet", not the companies row.
    assert body["nav"]["companyName"] == "Min verksamhet"

  async def test_seed_lists_and_agent_identity(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    for start, end in (("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-12-31")):
      await session.execute(
        text("INSERT INTO fiscal_periods (company_id, user_id, name, period_start, period_end) VALUES (:c, :u, :n, :s, :e)"),
        {"c": company_id, "u": user.id, "n": start[:4], "s": date.fromisoformat(start), "e": date.fromisoformat(end)},
      )
    await session.execute(
      text("INSERT INTO agent_profiles (company_id, display_name, avatar_id, verified_at) VALUES (:c, 'Anna', 'notionists-3', now())"),
      {"c": company_id},
    )
    body = (await client.get(URL)).json()
    # Newest period first, as period.list orders them.
    assert [p["name"] for p in body["seed"]["fiscalPeriods"]] == ["2026", "2025"]
    assert body["agentIdentity"] == {"displayName": "Anna", "avatarId": "notionists-3", "isVerified": True}

  async def test_ui_state_and_hidden_assistant_fab(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await session.execute(
      text("""
        INSERT INTO user_preferences (user_id, ui_state, hide_assistant_fab) VALUES (:u, CAST(:s AS jsonb), true)
        ON CONFLICT (user_id) DO UPDATE SET ui_state = EXCLUDED.ui_state, hide_assistant_fab = true
      """),
      {"u": user.id, "s": f'{{"trial_expired_ack": {{"{company_id}": true}}}}'},
    )
    body = (await client.get(URL)).json()
    assert body["hideAssistantFab"] is True
    assert body["uiState"]["trial_expired_ack"] == {str(company_id): True}
    assert body["trialDialog"]["initialAcknowledged"] is True

  async def test_stale_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    mine = await make_company(session, user, name="Mitt AB", active=False)
    await set_settings(session, mine, company_name="Mitt Nya AB")
    theirs = await make_company(session, other_user, name="Deras AB")

    # The resolver answers a company the user is not a member of (deleted or left since the preference was written).
    async def stale(_session: AsyncSession, _user_id: object) -> object:
      return theirs

    monkeypatch.setattr(dashboard, "get_active_company_id", stale)
    body = (await client.get(URL)).json()
    assert body["shell"] == "stale_company"
    assert body["companyId"] == str(theirs)
    ctx = body["companyContext"]
    assert ctx["company"] is None
    assert ctx["role"] is None
    assert ctx["entitlementState"] == "none"
    # The switcher still lists every company of the user, by its current name.
    assert [(e["company"]["id"], e["company"]["name"], e["role"]) for e in ctx["companies"]] == [(str(mine), "Mitt Nya AB", "owner")]
    assert "nav" not in body

  async def test_branded_host_partitions_the_switcher(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    byra = await new_team(session, user, kind="byra", role="owner", name="Siffra Byrå")
    await insert_brand(session, byra, "app.siffra.se")
    canonical = await make_company(session, user, name="Eget AB", active=False)
    client_company = await make_company(session, user, name="Klient AB", team_id=byra)
    body = (await client.get(URL, headers={"x-forwarded-host": "app.siffra.se"})).json()
    ctx = body["companyContext"]
    assert [e["company"]["id"] for e in ctx["companies"]] == [str(client_company)]
    assert ctx["foreignCompanies"] == [{"id": str(canonical), "name": "Eget AB", "domain": urlsplit(get_branding().app_url).hostname}]
    assert ctx["byraTeam"]["cockpitHref"] == "/clients"
    assert body["activeCompanyHomed"] is True

  async def test_signpost_when_active_company_is_homed_elsewhere(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    byra = await new_team(session, user, kind="byra", role="owner")
    await insert_brand(session, byra, "app.siffra.se")
    await make_company(session, user, name="Klient AB", team_id=byra)
    # On the canonical host the byrå's brand company is homed elsewhere.
    body = (await client.get(URL)).json()
    assert body["activeCompanyHomed"] is False
    assert body["signpost"]["activeCompanyName"] == "Klient AB"
    assert body["signpost"]["foreignCompanies"][0]["domain"] == "app.siffra.se"
    assert body["companyContext"]["byraTeam"]["cockpitHref"] == "https://app.siffra.se/clients"

  async def test_invite_only_brand_domain_bounces_a_stranger(self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User) -> None:
    team = await new_team(session, other_user, kind="byra")
    await insert_brand(session, team, "app.siffra.se", signup_mode="invite_only")
    await make_company(session, user)
    body = (await client.get(URL, headers={"x-forwarded-host": "app.siffra.se"})).json()
    assert body["bounceUrl"] is not None
    # A pending invite cookie lets the session stay.
    body = (await client.get(URL, params={"pending_invite": "true"}, headers={"x-forwarded-host": "app.siffra.se"})).json()
    assert body["bounceUrl"] is None

  async def test_stubbed_owners_answer_their_failure_defaults(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    body = (await client.get(URL)).json()
    nav = body["nav"]
    assert {k: nav[k] for k in ("hasWebshop", "hasMileage", "hasExpenseClaims", "arkivEnabled", "agentsEnabled")} == {
      "hasWebshop": False,
      "hasMileage": False,
      "hasExpenseClaims": False,
      "arkivEnabled": False,
      "agentsEnabled": False,
    }

  async def test_extension_nav_items_come_from_the_enabled_registry(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user)
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "tic,bolagsverket")
    # No shipped definition has a quickAction since tic lost its own (integrations_core.delta.05).
    assert (await client.get(URL)).json()["extensionNavItems"] == []
    # An enabled workspace with a quickAction, as tic's was before, gives its nav item.
    tic = next(d for d in catalog.ACCOUNTED_DEFINITIONS if d["slug"] == "tic")
    quick_action = {"label": "Företagsprofil", "description": "Visa offentliga uppgifter", "icon": "Briefcase", "href": "/e/general/tic", "order": 10}
    monkeypatch.setitem(tic, "quickAction", quick_action)
    monkeypatch.setattr(catalog, "_WORKSPACE_KEYS_ALL", (*catalog._WORKSPACE_KEYS_ALL, "general/tic"))
    body = (await client.get(URL)).json()
    assert body["extensionNavItems"] == [{"href": "/e/general/tic", "label": "Företagsprofil", "icon": "Briefcase"}]
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "")
    assert (await client.get(URL)).json()["extensionNavItems"] == []

  async def test_mileage_setting_shows_korjournal(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await set_settings(session, company_id, mileage_enabled=True, dimensions_enabled=True, quotes_enabled=False)
    nav = (await client.get(URL)).json()["nav"]
    assert nav["hasMileage"] is True
    assert nav["dimensionsEnabled"] is True
    assert nav["quotesEnabled"] is False

  async def test_the_spa_names_its_host(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    byra = await new_team(session, user, kind="byra", role="owner")
    await insert_brand(session, byra, "app.siffra.se")
    await make_company(session, user, name="Klient AB", team_id=byra)
    # The SPA calls the API cross-origin, so it names the host it is served on.
    body = (await client.get(URL, params={"host": "app.siffra.se"})).json()
    assert body["activeCompanyHomed"] is True
    assert body["companyContext"]["byraTeam"]["cockpitHref"] == "/clients"

  async def test_archived_company_drops_out_of_the_switcher(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # RLS (user_company_ids()) hid an archived company's membership and settings rows from the layout's reads.
    byra = await new_team(session, user, kind="byra", role="owner")
    await insert_brand(session, byra, "app.siffra.se")
    active = await make_company(session, user, name="Aktivt AB")
    archived = await make_company(session, user, name="Arkiverat AB", role="member", active=False, team_id=byra)
    await set_settings(session, archived, company_name="Arkiverat Nytt AB")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    body = (await client.get(URL)).json()
    ctx = body["companyContext"]
    assert [e["company"]["id"] for e in ctx["companies"]] == [str(active)]
    # Homed on the brand's domain, it would otherwise be a foreign signpost entry on the canonical host.
    assert ctx["foreignCompanies"] == []
    assert body["signpost"]["homedCompanies"] == [{"id": str(active), "name": "Aktivt AB"}]
    assert body["signpost"]["foreignCompanies"] == []
    assert ctx["lockedCompanyIds"] == []

  async def test_archived_active_company_is_stale(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    archived = await make_company(session, user, name="Arkiverat AB")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})

    # Should the resolver still answer the archived company, the memberships read no longer returns it.
    async def still_archived(_session: AsyncSession, _user_id: object) -> object:
      return archived

    monkeypatch.setattr(dashboard, "get_active_company_id", still_archived)
    body = (await client.get(URL)).json()
    assert body["shell"] == "stale_company"
    assert [e["company"]["id"] for e in body["companyContext"]["companies"]] == [str(other)]

  async def test_extension_nav_items_in_every_shell(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Static, needs no company: the layout passed getExtensionNavItems() to DashboardNav in all three shells.
    items = [{"href": "/e/demo", "label": "Demo", "icon": "Puzzle"}]
    monkeypatch.setattr(dashboard.integrations_service, "get_extension_nav_items", lambda: items)
    # Every row first: a request leaves the session acting as the user, whose triggers then refuse the inserts.
    theirs = await make_company(session, other_user)
    mine = await make_company(session, user, active=False)
    # The active company each shell resolves to: none, one the user is not a member of, their own.
    for shell, active in (("no_company", None), ("stale_company", theirs), ("company", mine)):

      async def resolve(_session: AsyncSession, _user_id: object, active: object = active) -> object:
        return active

      monkeypatch.setattr(dashboard, "get_active_company_id", resolve)
      body = (await client.get(URL)).json()
      assert (body["shell"], body["extensionNavItems"]) == (shell, items)

  async def test_missing_settings_row_is_null_not_an_error(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company_id})
    body = (await client.get(URL)).json()
    # The seed gets null (no settings row yet), not undefined (not fetched).
    assert body["settings"] is None
    assert body["settingsError"] is False

  async def test_failed_settings_read_is_flagged(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await make_company(session, user)
    await set_settings(session, company_id, company_name="Acme Konsult AB")

    async def broken(_session: AsyncSession, _company_id: object) -> object:
      raise SQLAlchemyError("boom")

    monkeypatch.setattr(dashboard.settings_service, "read_settings_row", broken)
    body = (await client.get(URL)).json()
    assert body["shell"] == "company"
    assert body["settings"] is None
    assert body["settingsError"] is True
    # The layout's other settings readers fall back as for a missing row.
    assert body["nav"]["companyName"] == "Min verksamhet"

  @pytest.mark.needs_stub("api.reports.service.get_dashboard_nav_flags")
  async def test_nav_flags_come_from_reports(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await session.execute(text("INSERT INTO webshop_orders (company_id, user_id) VALUES (:c, :u)"), {"c": company_id, "u": user.id})
    nav = (await client.get(URL)).json()["nav"]
    assert nav["hasWebshop"] is True
