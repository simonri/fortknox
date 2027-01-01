"""GET /dashboard/context: the server reads of Accounted's src/app/(dashboard)/layout.tsx (web_shell.web.01).

Accounted had no test for the layout. These pin its three shells (no company, a stale active company, the company
dashboard), the byrå team and legacy team fields, the switcher list with company_settings names, the home-domain
partition on a branded host, and the invite-only brand-domain bounce. The values whose owners are not ported yet
(nav flags, extension nav items, the arkiv and agents rollouts) answer Accounted's failure defaults until they land.

At the f55bc8614 pin (web_shell.delta.01) the layout resolves the menu's gates once (navGate: the capability surface,
the settings toggles, the nav flags and the rollouts of lib/navigation/nav-rollouts.ts) for the sidebar and the command
palette, reads the acceptance state (the analytics choice), and hands the CompanyProvider the chat, support-assistant,
booking-screen and send-order switches and the "Lägg till företag" link.
"""

from collections.abc import Awaitable, Callable, Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from api.common.route_context import request_user
from api.companies.branding import clear_brand_cache
from api.companies.branding_config import get_branding
from api.integrations import catalog
from api.integrations import service as integrations_service
from api.integrations.registry import extension_registry
from api.integrations.types import Extension
from api.models.user import User
from api.tests.fixtures.base import TEST_USER_INFO
from api.tests.fixtures.pg import insert_cash_account, insert_company_member, set_active_company
from api.tests.tenancy.conftest import make_company, new_team
from api.web_shell import dashboard
from api.web_shell import nav_rollouts as nav_rollouts_module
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
      # ASSISTANT_CHAT_ENABLED is on unless switched off (the switch's owner, platform.api.10, is not ported yet).
      "assistantChatEnabled": True,
      "trialEndsAt": None,
      "entitlementState": "none",
      "trialExpiredAt": None,
      # No BankID key in app_metadata: nothing to pick, straight into the journey.
      "addCompanyHref": "/onboarding",
    }
    # The shells without a company gate the menu as an enskild firma's, with nothing else on.
    assert body["navGate"] == {"entityType": "enskild_firma", "surface": {"hidden": [], "notForLegalForm": ["payroll"]}}
    assert body["acceptance"] == {"pending": ["terms", "dpa"], "analyticsConsent": None}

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
    assert ctx["assistantChatEnabled"] is True
    assert ctx["assistantChatUntil"] is None
    assert ctx["addCompanyHref"] == "/onboarding"
    assert (ctx["supportAssistant"], ctx["bookingScreen"], ctx["sendOrderSetup"]) == (False, False, False)
    # The sidebar's props: the company name, form and toggles moved into navGate.
    assert body["nav"] == {"isSandbox": False, "userName": "Anna Andersson", "userEmail": user.email}
    gate = body["navGate"]
    assert gate["entityType"] == "aktiebolag"
    assert gate["quotesEnabled"] is True
    assert gate["surface"] == {"hidden": [], "notForLegalForm": []}
    assert body["showDiscordInvite"] is False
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
    assert body["analytics"]["company"]["name"] == "Bolaget AB"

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
    gate = body["navGate"]
    assert {k: gate[k] for k in ("hasWebshop", "hasMileage", "hasExpenseClaims", "hasPosSales")} == {
      "hasWebshop": False,
      "hasMileage": False,
      "hasExpenseClaims": False,
      "hasPosSales": False,
    }
    # The rollouts (lib/navigation/nav-rollouts.ts) answer off, the chat row on, until their owners land.
    assert {k: v for k, v in gate.items() if k.endswith("Enabled") and k not in ("dimensionsEnabled", "salesOrdersEnabled", "quotesEnabled")} == {
      "arkivEnabled": False,
      "arkivBrainEnabled": False,
      # The Agenter page is on outside hosted production.
      "agentsEnabled": True,
      "inkorgV2Enabled": False,
      "bookingScreenEnabled": False,
      "autogiroEnabled": False,
      "signingEnabled": False,
      "bolagetEnabled": False,
      "bolagetMoneyEnabled": False,
      "commitmentsEnabled": False,
      "companyQuestionsEnabled": False,
      "agentPictureEnabled": False,
      "assistantChatEnabled": True,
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
    gate = (await client.get(URL)).json()["navGate"]
    assert gate["hasMileage"] is True
    assert gate["dimensionsEnabled"] is True
    assert gate["quotesEnabled"] is False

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
    company_id = await make_company(session, user, name="Acme AB")
    await set_settings(session, company_id, company_name="Acme Konsult AB")

    async def broken(_session: AsyncSession, _company_id: object) -> object:
      raise SQLAlchemyError("boom")

    monkeypatch.setattr(dashboard.settings_service, "read_settings_row", broken)
    body = (await client.get(URL)).json()
    assert body["shell"] == "company"
    assert body["settings"] is None
    assert body["settingsError"] is True
    # The layout's other settings readers fall back as for a missing row: the companies row's form, the toggles' defaults.
    assert body["companyContext"]["company"]["entity_type"] == "aktiebolag"
    assert body["navGate"]["quotesEnabled"] is True

  async def test_nav_flags_come_from_reports(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await session.execute(
      text("""
        INSERT INTO webshop_orders
          (company_id, user_id, platform, store_scope, external_id, platform_order_id, order_number, status, order_date, currency, total)
        VALUES (:c, :u, 'shopify', 'butik', 'o1', 'o1', '1001', 'paid', DATE '2026-05-01', 'SEK', 100)
      """),
      {"c": company_id, "u": user.id},
    )
    gate = (await client.get(URL)).json()["navGate"]
    assert [gate[flag] for flag in ("hasWebshop", "hasMileage", "hasExpenseClaims", "hasPosSales")] == [True, False, False, False]

  async def test_failed_seed_read_is_not_seeded(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await make_company(session, user)

    async def broken(_session: AsyncSession, _company_id: object) -> None:
      return None

    monkeypatch.setattr(dashboard, "_seed_cash_accounts", broken)
    body = (await client.get(URL)).json()
    # A failed read is null (not fetched), never an empty list standing as the answer.
    assert body["seed"] == {"fiscalPeriods": [], "cashAccounts": None}

  async def test_analytics_choice_is_the_stored_column(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    await session.execute(
      text("""
        INSERT INTO user_preferences (user_id, analytics_consent) VALUES (:u, false)
        ON CONFLICT (user_id) DO UPDATE SET analytics_consent = false
      """),
      {"u": user.id},
    )
    body = (await client.get(URL)).json()
    # Switched off stays off: AnalyticsIdentify gets analyticsConsent false and never starts PostHog.
    assert body["acceptance"] == {"pending": ["terms", "dpa"], "analyticsConsent": False}

  async def test_rollouts_follow_their_owners(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await make_company(session, user)
    await session.execute(text("UPDATE companies SET bolaget_registers_enabled = true WHERE id = :c"), {"c": company_id})
    monkeypatch.setattr(nav_rollouts_module.arkiv_service, "is_arkiv_section_enabled", lambda cid: cid == str(company_id))
    monkeypatch.setattr(nav_rollouts_module.env_switches, "assistant_chat_row_shown", lambda _today: False)
    gate = (await client.get(URL)).json()["navGate"]
    assert gate["arkivEnabled"] is True
    assert gate["assistantChatEnabled"] is False
    # A company set up from a formation opens the register rows outside the Bolaget rollout.
    assert gate["bolagetEnabled"] is True
    assert gate["bolagetMoneyEnabled"] is False

  async def test_invoicer_is_never_offered_the_assistant(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user)
    # An installation with an AI backend, and the support assistant switched on for the company.
    monkeypatch.setattr(dashboard, "get_ai_status", lambda: SimpleNamespace(assistant_available=True, configured=True))
    monkeypatch.setattr(dashboard.agent_rollouts, "is_support_assistant_enabled", lambda _cid: True)
    ctx = (await client.get(URL)).json()["companyContext"]
    assert (ctx["assistantAvailable"], ctx["supportAssistant"]) == (True, True)
    # The same company for the invoicing-only role: the assistant reads the whole company, so neither is offered.
    monkeypatch.setattr(dashboard, "is_invoicer_role", lambda role: role == "owner")
    ctx = (await client.get(URL)).json()["companyContext"]
    assert (ctx["assistantAvailable"], ctx["supportAssistant"]) == (False, False)

  async def test_an_invoicer_gets_the_company_shell_without_what_the_role_may_not_read(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await make_company(session, other_user, name="Acme AB", active=False)
    await insert_company_member(session, company_id, user.id, "invoicer")
    await set_active_company(session, user.id, company_id)
    await set_settings(session, company_id, company_name="Acme Konsult AB")
    await session.execute(
      text("INSERT INTO fiscal_periods (company_id, user_id, name, period_start, period_end) VALUES (:c, :u, '2026', '2026-01-01', '2026-12-31')"),
      {"c": company_id, "u": other_user.id},
    )
    await session.execute(
      text("INSERT INTO agent_profiles (company_id, display_name, avatar_id, verified_at) VALUES (:c, 'Anna', 'notionists-3', now())"), {"c": company_id}
    )
    await insert_cash_account(session, company_id, "1930")

    async def every_flag(_session: AsyncSession, _company_id: object) -> dict[str, bool]:
      return {"hasWebshop": True, "hasMileageTrips": True, "hasExpenseClaims": True, "hasPosSales": True}

    monkeypatch.setattr(dashboard.reports_service, "get_dashboard_nav_flags", every_flag)
    body = (await client.get(URL)).json()

    assert (body["shell"], body["companyId"]) == ("company", str(company_id))
    ctx = body["companyContext"]
    assert (ctx["role"], ctx["company"]["name"]) == ("invoicer", "Acme Konsult AB")
    assert [(e["company"]["name"], e["role"]) for e in ctx["companies"]] == [("Acme Konsult AB", "invoicer")]
    # The *_select_invoicer policies gave the role the fiscal years, never the bank or the agent profile.
    assert [p["name"] for p in body["seed"]["fiscalPeriods"]] == ["2026"]
    assert body["seed"]["cashAccounts"] == []
    assert body["agentIdentity"] == {"displayName": None, "avatarId": None, "isVerified": False}
    gate = body["navGate"]
    assert not any(gate[flag] for flag in ("hasWebshop", "hasMileage", "hasExpenseClaims", "hasPosSales"))

  async def test_capability_surface_composition(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await make_company(session, user)
    calls: list[str] = []

    async def stored(_session: AsyncSession, _company_id: object) -> dict[str, object]:
      return {"id": "standard", "version": 1}

    def inputs(company: dict[str, object], _entitlements: dict[str, object]) -> dict[str, object]:
      return {"profileId": company["profileId"]}

    def resolve(nav_inputs: dict[str, object]) -> dict[str, object]:
      calls.append("resolve" + ("+obligations" if "openObligations" in nav_inputs else ""))
      return dict(nav_inputs)

    async def obligations(_session: AsyncSession, _company_id: object, ids: list[str]) -> dict[str, list[str]]:
      return {ids[0]: ["open_salary_runs"]}

    monkeypatch.setattr(dashboard.module_capabilities, "read_stored_profile", stored)
    monkeypatch.setattr(dashboard.module_capabilities, "capability_inputs_from_entitlements", inputs)
    monkeypatch.setattr(dashboard.module_capabilities, "resolve_capabilities", resolve)
    monkeypatch.setattr(dashboard.module_capabilities, "switched_off_package_ids", lambda _caps: ["payroll"])
    monkeypatch.setattr(dashboard.module_capabilities, "load_open_obligations", obligations)
    monkeypatch.setattr(dashboard.module_capabilities, "capability_surface", lambda caps: {"hidden": [str(caps["profileId"])], "notForLegalForm": []})
    gate = (await client.get(URL)).json()["navGate"]
    # A switched-off package with open obligations is resolved again with them, so it winds down in the menu.
    assert calls == ["resolve", "resolve+obligations"]
    assert gate["surface"] == {"hidden": ["standard"], "notForLegalForm": []}

  async def test_capability_surface_hides_a_package_the_company_switched_off(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await session.execute(
      text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, 'package:payroll', false)"), {"c": company_id}
    )
    gate = (await client.get(URL)).json()["navGate"]
    # Nothing open in payroll, so the package is off rather than winding down and its module leaves the menu.
    assert "payroll" in gate["surface"]["hidden"]


type EngagementsService = Callable[[AsyncSession, object, list[Any]], Awaitable[list[Any]]]


@pytest.fixture
def bankid_user(app: FastAPI) -> Callable[[dict[str, object]], None]:
  """Sign the `client` fixture's user in with this app_metadata (the verified token's snapshot)."""

  def sign_in(app_metadata: dict[str, object]) -> None:
    app.dependency_overrides[request_user] = lambda: TEST_USER_INFO.model_copy(update={"app_metadata": app_metadata})

  return sign_in


@pytest.fixture
def tic_service(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[EngagementsService | None], list[list[Any]]]]:
  """Enable the tic extension and register it with `service` as its addable-engagements service (None: registered
  without one). Returns the member org numbers each call received."""
  monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "tic")
  calls: list[list[Any]] = []

  def register(service: EngagementsService | None) -> list[list[Any]]:
    async def recording(session: AsyncSession, user_id: object, member_org_numbers: list[Any]) -> list[Any]:
      calls.append(member_org_numbers)
      assert service is not None
      return await service(session, user_id, member_org_numbers)

    services = {dashboard.ADDABLE_BANKID_ENGAGEMENTS_SERVICE: recording} if service is not None else None
    extension_registry.register(Extension(id="tic", name="TIC", version="1.0.0", services=services))
    return calls

  yield register
  extension_registry.unregister("tic")


def addable(*roles: dict[str, object]) -> EngagementsService:
  async def service(_session: AsyncSession, _user_id: object, _member_org_numbers: list[Any]) -> list[Any]:
    return list(roles)

  return service


ENGAGEMENT = {"companyRegistrationNumber": "5569876543", "companyName": "Annat AB"}


@pytest.mark.asyncio
class TestAddCompanyHref:
  """The layout's companyAddHref (components/settings/company-deletion.ts addCompanyHref): the BankID picker door when
  an engagement can be added, the journey directly when none can, the picker door when the read failed."""

  async def test_account_without_bankid_keys_goes_to_the_journey(self, client: httpx.AsyncClient, bankid_user: Any, tic_service: Any) -> None:
    calls = tic_service(addable(ENGAGEMENT))
    bankid_user({"has_password": True})
    assert (await client.get(URL)).json()["companyContext"]["addCompanyHref"] == "/onboarding"
    # mayHaveBankIdEngagements is false: the engagements are not even read.
    assert calls == []

  async def test_unlinked_account_keeps_the_key_and_is_read(self, client: httpx.AsyncClient, bankid_user: Any, tic_service: Any) -> None:
    calls = tic_service(addable(ENGAGEMENT))
    # Unlinking sets the flag to false but keeps the key: key presence, not the value.
    bankid_user({"bankid_linked": False})
    assert (await client.get(URL)).json()["companyContext"]["addCompanyHref"] == "/select-company?choose=1"
    assert calls == [[]]

  async def test_tic_disabled_goes_to_the_journey(self, client: httpx.AsyncClient, bankid_user: Any, tic_service: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = tic_service(addable(ENGAGEMENT))
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "")
    bankid_user({"bankid_linked": True})
    assert (await client.get(URL)).json()["companyContext"]["addCompanyHref"] == "/onboarding"
    assert calls == []

  async def test_tic_enabled_but_not_registered_goes_to_the_journey(self, client: httpx.AsyncClient, bankid_user: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "tic")
    bankid_user({"bankid_linked": True})
    assert extension_registry.get("tic") is None
    assert (await client.get(URL)).json()["companyContext"]["addCompanyHref"] == "/onboarding"

  async def test_tic_registered_without_the_service_goes_to_the_journey(self, client: httpx.AsyncClient, bankid_user: Any, tic_service: Any) -> None:
    tic_service(None)
    bankid_user({"bankid_pending": True})
    assert (await client.get(URL)).json()["companyContext"]["addCompanyHref"] == "/onboarding"

  async def test_an_addable_engagement_opens_the_picker(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, bankid_user: Any, tic_service: Any
  ) -> None:
    company_id = await make_company(session, user)
    await session.execute(text("UPDATE companies SET org_number = '5561234567' WHERE id = :c"), {"c": company_id})
    calls = tic_service(addable(ENGAGEMENT))
    bankid_user({"bankid_linked": True})
    body = (await client.get(URL)).json()
    assert body["shell"] == "company"
    assert body["companyContext"]["addCompanyHref"] == "/select-company?choose=1"
    # The org numbers of the user's own non-archived companies, which the service leaves out.
    assert calls == [["5561234567"]]

  async def test_no_addable_engagement_goes_to_the_journey(self, client: httpx.AsyncClient, bankid_user: Any, tic_service: Any) -> None:
    tic_service(addable())
    bankid_user({"bankid_linked": True})
    assert (await client.get(URL)).json()["companyContext"]["addCompanyHref"] == "/onboarding"

  async def test_a_failed_read_keeps_the_picker_door(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, bankid_user: Any, tic_service: Any
  ) -> None:
    async def failing(session: AsyncSession, _user_id: object, _member_org_numbers: list[Any]) -> list[Any]:
      await session.execute(text("SELECT company_roles FROM no_such_table"))
      return [ENGAGEMENT]

    await make_company(session, user)
    tic_service(failing)
    bankid_user({"bankid_linked": True})
    body = (await client.get(URL)).json()
    # The failed read rolls back to its savepoint: the rest of the context still reads.
    assert body["shell"] == "company"
    assert body["companyContext"]["addCompanyHref"] == "/select-company?choose=1"
