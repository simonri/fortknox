"""The server halves of tenancy's pages (tenancy.web.01): api.companies.page_endpoints and api.teams.page_endpoints.

Accounted had no tests for these server components and the switch action's route; the cases pin the decisions the
pages made on the server (redirect targets, the candidate filter, the owner/admin gate), so the TanStack pages only
render what these answer.
"""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.auth.identity import Factor, InMemoryIdentityProvider, set_identity_provider
from api.common.dates import today_iso_stockholm
from api.companies import page_endpoints as company_pages
from api.companies.active_company import CompanyContextError
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import service as supplier_invoices
from api.teams import page_endpoints as team_pages
from api.tests.fixtures.pg import (
  Seeded,
  insert_company,
  insert_company_member,
  insert_document,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
)
from api.tests.tenancy.conftest import fake_while_stubbed, make_company, new_team
from api.tests.tenancy.test_byra_routes import anonymous
from api.transactions import service as banking
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def scb_on(monkeypatch: pytest.MonkeyPatch) -> None:
  # The SCB credentials isScbConfigured reads (parties ported it in parties.api.01: set, it answers True).
  monkeypatch.setattr(settings, "SCB_API_CERT_PFX_BASE64", "AAAA")
  monkeypatch.setattr(settings, "SCB_API_CERT_PASSWORD", "x")
  fake_while_stubbed(monkeypatch, company_pages.parties, "is_scb_configured", lambda: True)


async def active_company_id(session: AsyncSession, user: User) -> Any:
  return (await session.execute(text("SELECT active_company_id FROM user_preferences WHERE user_id = :u"), {"u": user.id})).scalar_one_or_none()


# ── POST /company/switch ─────────────────────────────────────────────────────────────────────────────────────


class TestCompanySwitch:
  """Port of src/app/api/company/switch/__tests__/route.test.ts (11 cases; the route ported early by
  tenancy.delta.07). setActiveCompany's write is real, its failures are faked on the name the route calls, and
  resolveStartPath is recorded where the TS mocked it."""

  @pytest.fixture
  def start_paths(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    asked: list[tuple[Any, Any]] = []
    real = company_pages.resolve_start_path

    async def recording(session: AsyncSession, user_id: Any, company_id: Any = None) -> str:
      asked.append((user_id, company_id))
      return await real(session, user_id, company_id)

    monkeypatch.setattr(company_pages, "resolve_start_path", recording)
    return asked

  def failing_switch(self, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    async def failing(*_: Any) -> None:
      raise error

    monkeypatch.setattr(company_pages, "set_active_company", failing)

  async def test_returns_401_when_signed_out_without_touching_the_active_company(self, app: FastAPI, session: AsyncSession, user: User) -> None:
    mine = await make_company(session, user)
    other = await make_company(session, user, name="Beta AB", active=False)
    assert (await anonymous(app, "POST", "/company/switch", json={"company_id": str(other)})).status_code == 401
    assert await active_company_id(session, user) == mine

  async def test_refuses_a_session_below_the_mfa_level_its_user_has_enrolled_for(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    provider = InMemoryIdentityProvider()
    provider.add_user("auth0|test-user", "test@example.com", factors=[Factor(id="f1", factor_type="totp", status="verified")])
    set_identity_provider(provider)
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    monkeypatch.setattr(settings, "REQUIRE_MFA", "false")
    try:
      mine = await make_company(session, user)
      other = await make_company(session, user, name="Beta AB", active=False)
      response = await client.post("/company/switch", json={"company_id": str(other)})
    finally:
      set_identity_provider(None)
    assert response.status_code == 403
    assert await active_company_id(session, user) == mine

  async def test_returns_400_for_a_missing_or_malformed_company_id(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    mine = await make_company(session, user)
    for body in ({}, {"company_id": "not-a-uuid"}, {"company_id": 42}):
      assert (await client.post("/company/switch", json=body)).status_code == 400
    assert await active_company_id(session, user) == mine

  async def test_returns_400_for_a_body_that_is_not_json(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    mine = await make_company(session, user)
    response = await client.post("/company/switch", content=b"company_id=x", headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert await active_company_id(session, user) == mine

  async def test_saves_the_company_as_active_and_names_it_in_the_answer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, start_paths: list[tuple[Any, Any]]
  ) -> None:
    await make_company(session, user, name="Alpha AB")
    other = await make_company(session, user, name="Beta AB", active=False)
    response = await client.post("/company/switch", json={"company_id": str(other)})
    assert response.status_code == 200
    assert response.json() == {"data": {"company_id": str(other), "start_path": "/"}}
    assert await active_company_id(session, user) == other

  async def test_answers_the_persons_start_page_in_the_company_switched_to(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, start_paths: list[tuple[Any, Any]]
  ) -> None:
    mine = await make_company(session, user, name="Alpha AB")
    other = await make_company(session, user, name="Beta AB", active=False)
    # The choice for the company switched to; another for the company left, which must not be read.
    await session.execute(
      text("UPDATE user_preferences SET ui_state = CAST(:s AS jsonb) WHERE user_id = :u"),
      {"s": json.dumps({"start_page": {str(other): "supplier_invoices", str(mine): "invoices"}}), "u": user.id},
    )
    response = await client.post("/company/switch", json={"company_id": str(other)})
    assert response.status_code == 200
    assert response.json()["data"]["start_path"] == "/supplier-invoices"
    # Asked for the company switched to, after the switch was saved.
    assert start_paths == [(user.id, str(other))]

  async def test_never_asks_for_a_start_page_when_the_switch_is_refused(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, start_paths: list[tuple[Any, Any]]
  ) -> None:
    await make_company(session, user)
    theirs = await insert_company(session, await insert_user(session), name="Främmande AB")
    await client.post("/company/switch", json={"company_id": str(theirs)})
    assert start_paths == []

  async def test_maps_a_missing_membership_to_company_switch_not_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    mine = await make_company(session, user)
    theirs = await insert_company(session, await insert_user(session), name="Främmande AB")
    response = await client.post("/company/switch", json={"company_id": str(theirs)})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "COMPANY_SWITCH_NOT_MEMBER"
    assert response.json()["error"]["message"] == "Du har inte tillgång till detta företag."
    assert await active_company_id(session, user) == mine

  async def test_maps_a_company_paused_for_this_membership_to_company_switch_locked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user)
    self.failing_switch(monkeypatch, CompanyContextError("Company is frozen for this membership", "company_locked"))
    response = await client.post("/company/switch", json={"company_id": str(uuid4())})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "COMPANY_SWITCH_LOCKED"

  async def test_maps_a_failed_or_unverified_write_to_a_retryable_persist_failed_never_to_missing_access(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user)
    self.failing_switch(monkeypatch, CompanyContextError("Active company write did not persist", "persist_failed"))
    response = await client.post("/company/switch", json={"company_id": str(uuid4())})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "COMPANY_SWITCH_PERSIST_FAILED"

  async def test_maps_an_unexpected_error_to_persist_failed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await make_company(session, user)
    self.failing_switch(monkeypatch, RuntimeError("connection reset"))
    response = await client.post("/company/switch", json={"company_id": str(uuid4())})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "COMPANY_SWITCH_PERSIST_FAILED"
    # The raw cause stays in the log, never in the answer.
    assert "connection reset" not in response.text


# ── POST /select-company ─────────────────────────────────────────────────────────────────────────────────────


def role(org: str, *, name: str = "Bolaget AB", ended: str | None = None) -> dict[str, Any]:
  entry: dict[str, Any] = {"companyRegistrationNumber": org, "companyName": name, "positionTitle": "Styrelseledamot"}
  if ended is not None:
    entry["positionEnd"] = ended
  return entry


async def set_enrichment(session: AsyncSession, user: User, roles: list[dict[str, Any]], *, age: timedelta = timedelta(0)) -> None:
  stamp = datetime.now(UTC) - age
  await session.execute(
    text("""
      INSERT INTO bankid_enrichment (user_id, company_roles, created_at, updated_at)
      VALUES (:u, CAST(:r AS jsonb), :t, :t)
    """),
    {"u": user.id, "r": json.dumps(roles), "t": stamp},
  )


class TestSelectCompany:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/select-company", json={})).status_code == 401

  async def test_an_accepted_invite_cookie_goes_straight_to_the_app(self, client: httpx.AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[Any, Any, str]] = []

    async def accept(session: AsyncSession, user_id: Any, email: str | None, token: str) -> bool:
      seen.append((user_id, email, token))
      return True

    monkeypatch.setattr(company_pages, "accept_pending_invite_by_token", accept)
    response = await client.post("/select-company", json={"invite_token": "gnubok_inv_abc"})
    assert response.json() == {"data": {"redirect": "/"}}
    assert seen == [(user.id, user.email, "gnubok_inv_abc")]

  async def test_nothing_to_choose_and_no_company_opens_the_onboarding_journey(self, client: httpx.AsyncClient) -> None:
    response = await client.post("/select-company", json={})
    assert response.json() == {"data": {"redirect": "/onboarding"}}

  async def test_nothing_to_choose_with_a_company_opens_the_app(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    response = await client.post("/select-company", json={})
    assert response.json() == {"data": {"redirect": "/"}}

  async def test_choose_goes_to_the_journey_even_with_a_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    response = await client.post("/select-company", json={"choose": "1"})
    assert response.json() == {"data": {"redirect": "/onboarding"}}

  async def test_an_archived_membership_does_not_count_as_a_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})
    response = await client.post("/select-company", json={})
    assert response.json() == {"data": {"redirect": "/onboarding"}}

  async def test_lists_only_current_engagements_not_already_added(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    await session.execute(text("UPDATE companies SET org_number = '556012-5790' WHERE id = :c"), {"c": company})
    await session.execute(
      text("INSERT INTO profiles (id, email, full_name) VALUES (:u, :e, 'Anna Maria Svensson') ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name"),
      {"u": user.id, "e": user.email},
    )
    fresh = role("5591234567", name="Nytt AB")
    await set_enrichment(session, user, [fresh, role("5560125790", name="Redan tillagt AB"), role("5569876543", ended="2024-01-01")])
    response = await client.post("/select-company", json={})
    assert response.json() == {"data": {"redirect": None, "firstName": "Anna", "roles": [fresh], "enrichmentStale": False, "hasPendingInvite": False}}

  async def test_drops_engagements_in_companies_that_no_longer_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # crm#1034: a struck-off, merged or dissolved company keeps its last board in the register for good.
    live = {**role("5591234567", name="Levande AB"), "companyStatus": "Active"}
    struck_off = {**role("5567654321", name="Avregistrerat AB"), "companyStatus": "CompanyStruckOffByBolagsverket"}
    liquidated = {**role("5561112223", name="Likviderat AB"), "companyStatus": "LiquidationTerminated"}
    await set_enrichment(session, user, [live, struck_off, liquidated])
    data = (await client.post("/select-company", json={})).json()["data"]
    assert data["roles"] == [live]

  async def test_flags_enrichment_older_than_seven_days_as_stale(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await set_enrichment(session, user, [role("5591234567")], age=timedelta(days=8))
    data = (await client.post("/select-company", json={})).json()["data"]
    assert data["enrichmentStale"] is True
    assert data["firstName"] is None

  async def test_flags_a_pending_invitation_for_the_email(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    owner_id = await insert_user(session)
    company = await insert_company(session, owner_id, name="Inbjudande AB")
    await insert_company_member(session, company, owner_id, "owner")
    await session.execute(
      text("""
        INSERT INTO company_invitations (company_id, email, role, invited_by, token_hash, status, expires_at)
        VALUES (:c, :e, 'member', :o, :t, 'pending', now() + interval '7 days')
      """),
      {"c": company, "e": user.email, "o": owner_id, "t": f"hash-{uuid4()}"},
    )
    await set_enrichment(session, user, [role("5591234567")])
    data = (await client.post("/select-company", json={})).json()["data"]
    assert data["hasPendingInvite"] is True


# ── POST /company/new/context ────────────────────────────────────────────────────────────────────────────────


class TestNewCompanyContext:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/company/new/context")).status_code == 401

  async def test_binds_to_the_personal_team_never_the_byra_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User, scb_on: None) -> None:
    await new_team(session, user, kind="byra")
    personal = await new_team(session, user, kind="personal")
    response = await client.post("/company/new/context")
    assert response.json() == {"data": {"userId": str(user.id), "teamId": str(personal), "companySearchEnabled": True}}

  async def test_creates_the_personal_team_when_missing(self, client: httpx.AsyncClient, session: AsyncSession, user: User, scb_on: None) -> None:
    team_id = (await client.post("/company/new/context")).json()["data"]["teamId"]
    row = (await session.execute(text("SELECT t.kind, tm.role FROM teams t JOIN team_members tm ON tm.team_id = t.id WHERE t.id = :t"), {"t": team_id})).one()
    assert (row.kind, row.role) == ("personal", "owner")


# ── GET /clients/new-client ──────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def team_scb_on(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, team_pages.parties, "is_scb_configured", lambda: False)


class TestNewClientContext:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/clients/new-client")).status_code == 401

  async def test_redirects_a_non_byra_user_to_the_dashboard(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await new_team(session, user, kind="personal")
    assert (await client.get("/clients/new-client")).json() == {"data": {"redirect": "/"}}

  async def test_redirects_a_plain_byra_member_to_the_client_list(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await new_team(session, user, kind="byra", role="member")
    assert (await client.get("/clients/new-client")).json() == {"data": {"redirect": "/clients"}}

  async def test_hands_an_owner_or_admin_the_byra_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User, team_scb_on: None) -> None:
    team_id = await new_team(session, user, kind="byra", role="admin")
    assert (await client.get("/clients/new-client")).json() == {
      "data": {"redirect": None, "userId": str(user.id), "teamId": str(team_id), "companySearchEnabled": False}
    }


@pytest.fixture
def deadline_days(monkeypatch: pytest.MonkeyPatch) -> None:
  """status-engine.ts daysUntilDeadline (tax's stub): whole days from today to the due date, rounded up."""
  from api.deadlines import service as deadlines

  def days(due_date: str) -> int:
    return (date.fromisoformat(due_date) - date.today()).days

  fake_while_stubbed(monkeypatch, deadlines, "days_until_deadline", days, "2026-01-01")


# ── GET /byra/overview ───────────────────────────────────────────────────────────────────────────────────────


class TestByraOverview:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/byra/overview")).status_code == 401

  async def test_redirects_a_non_byra_user_to_the_dashboard(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user)
    assert (await client.get("/byra/overview")).json() == {"data": {"redirect": "/"}}

  async def test_answers_the_overview_to_byra_staff_without_a_company_of_their_own(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user, kind="byra", role="member", name="Siffra")
    assert (await client.get("/byra/overview")).json() == {
      "data": {"redirect": None, "team": {"id": str(team_id), "name": "Siffra"}, "role": "member", "clients": [], "bankSwitchCampaign": None}
    }

  async def test_aggregates_one_urgency_sorted_row_per_client_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, deadline_days: None
  ) -> None:
    # Moved here from GET /clients (gone upstream at f55bc8614): the same fetchClientOverview behind the cockpit.
    team_id = await new_team(session, user, kind="byra", role="admin", name="Siffra")
    c1 = await make_company(session, user, name="Alpha AB", active=False, team_id=team_id)
    c2 = await make_company(session, user, name="Beta AB", active=False, team_id=team_id)
    await session.execute(text("UPDATE companies SET org_number = '5560125790' WHERE id = :c"), {"c": c1})
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, company_name) VALUES (:c, :u, 'Alpha Redovisning AB')"), {"c": c1, "u": user.id}
    )
    # Unbooked transactions (the canonical predicate): three for c1, one for c2.
    for company_id, count in ((c1, 3), (c2, 1)):
      for _ in range(count):
        await insert_transaction(session, company_id, user.id)
    # An inbox item whose document became nothing yet, and that document still unlinked.
    seeded_c1 = Seeded(user.id, c1, await insert_fiscal_period(session, user.id, c1))
    document_id = await insert_document(session, seeded_c1, None)
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, document_id) VALUES (:c, :u, :d)"), {"c": c1, "u": user.id, "d": document_id}
    )
    # c2 has an overdue deadline; c1 a posted verifikat.
    due = (date.today() - timedelta(days=5)).isoformat()
    await session.execute(
      text("""
        INSERT INTO deadlines (company_id, user_id, title, due_date, tax_deadline_type, status, is_completed)
        VALUES (:c, :u, 'Momsdeklaration', CAST(CAST(:d AS text) AS date), 'vat_declaration', 'overdue', false)
      """),
      {"c": c2, "u": user.id, "d": due},
    )
    await insert_posted_journal_entry(session, seeded_c1, voucher_number=1, entry_date=date(2026, 7, 15))

    response = await client.get("/byra/overview")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["team"] == {"id": str(team_id), "name": "Siffra"}
    assert data["role"] == "admin"
    # Urgency sort: c2 (overdue deadline) before c1 (bigger unbooked pile).
    assert [c["companyId"] for c in data["clients"]] == [str(c2), str(c1)]
    first, second = data["clients"]
    assert (first["name"], first["unbookedCount"], first["inboxCount"], first["lastBookedDate"]) == ("Beta AB", 1, 0, None)
    assert (first["nextDeadline"]["urgency"], first["nextDeadline"]["dueDate"]) == ("overdue", due)
    # The company_settings display name wins over the frozen companies.name.
    assert second == {
      "companyId": str(c1),
      "name": "Alpha Redovisning AB",
      "orgNumber": "5560125790",
      "clientNumber": None,
      "unbookedCount": 3,
      "inboxCount": 1,
      "nextDeadline": None,
      "lastBookedDate": "2026-07-15",
    }

  async def test_carries_the_byras_customer_number_and_leaves_the_campaign_and_attest_out_while_their_owners_are_stubs(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    team_id = await new_team(session, user, kind="byra", role="admin", name="Siffra")
    numbered = await make_company(session, user, name="Alpha AB", active=False, team_id=team_id)
    await make_company(session, user, name="Beta AB", active=False, team_id=team_id)
    await session.execute(text("UPDATE companies SET byra_client_number = 'K-1042' WHERE id = :c"), {"c": numbered})

    data = (await client.get("/byra/overview", params={"attest": "1"})).json()["data"]
    assert {c["name"]: c["clientNumber"] for c in data["clients"]} == {"Alpha AB": "K-1042", "Beta AB": None}
    # switchCampaign and loadAttestQueues are banking's and purchasing's stubs: campaign off, attest read failed.
    assert data["bankSwitchCampaign"] is None
    assert all("bankSwitch" not in c and "attest" not in c for c in data["clients"])

  async def test_answers_the_bank_switch_state_and_the_attest_queues_when_asked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    team_id = await new_team(session, user, kind="byra", role="admin", name="Siffra")
    switched = str(await make_company(session, user, name="Alpha AB", active=False, team_id=team_id))
    pending = str(await make_company(session, user, name="Beta AB", active=False, team_id=team_id))
    state = {"deadline": "2026-11-09", "days_left": 12, "passed": False, "urgent": True, "uncovered": []}
    states = {
      switched: {**state, "state": "done", "pending": [], "open_payments": 1},
      pending: {**state, "state": "pending", "pending": [{"connection_id": "c1", "bank_name": "Swedbank"}], "open_payments": 0},
    }
    queue = {"count": 2, "next_due": "2026-12-10", "overdue": 1}
    asked: list[Any] = []

    async def switch_states_for_companies(_session: AsyncSession, company_ids: list[str] | None, *, now: Any = None) -> dict[str, Any]:
      return {k: v for k, v in states.items() if k in (company_ids or [])}

    async def load_attest_queues(_session: AsyncSession, company_ids: list[str], today: str) -> dict[str, Any]:
      asked.append((sorted(company_ids), today))
      return {pending: {"waiting": queue, "ready": {"count": 0, "next_due": None, "overdue": 0}}}

    monkeypatch.setattr(banking, "switch_campaign", lambda: {"on": True, "deadline": "2026-11-09"})
    monkeypatch.setattr(banking, "switch_days_left", lambda deadline, now=None: -1)
    monkeypatch.setattr(banking, "switch_states_for_companies", switch_states_for_companies)
    monkeypatch.setattr(supplier_invoices, "load_attest_queues", load_attest_queues)

    data = (await client.get("/byra/overview")).json()["data"]
    assert data["bankSwitchCampaign"] == {"deadline": "2026-11-09", "passed": True}
    by_id = {c["companyId"]: c for c in data["clients"]}
    assert by_id[switched]["bankSwitch"] == {"state": "done", "deadline": "2026-11-09", "daysLeft": 12, "banks": []}
    assert by_id[pending]["bankSwitch"] == {"state": "pending", "deadline": "2026-11-09", "daysLeft": 12, "banks": ["Swedbank"]}
    # The byrå home does not ask for the attest queues.
    assert asked == []
    assert all("attest" not in c for c in data["clients"])

    data = (await client.get("/byra/overview", params={"attest": "1"})).json()["data"]
    by_id = {c["companyId"]: c for c in data["clients"]}
    assert by_id[pending]["attest"]["waiting"] == queue
    assert by_id[switched]["attest"] is None
    assert asked == [(sorted([switched, pending]), today_iso_stockholm())]


# ── GET /byra/kpi ────────────────────────────────────────────────────────────────────────────────────────────


class TestByraKpi:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/byra/kpi")).status_code == 401

  async def test_redirects_a_non_byra_user_to_the_dashboard(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/byra/kpi")).json() == {"data": {"redirect": "/"}}

  async def test_answers_the_empty_overview_for_a_byra_without_clients(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user, kind="byra", role="owner", name="Siffra")
    data = (await client.get("/byra/kpi", params={"period": "quarter"})).json()["data"]
    assert data["redirect"] is None
    assert data["team"] == {"id": str(team_id), "name": "Siffra"}
    assert (data["role"], data["preset"], data["allClients"], data["selectedIds"], data["rows"], data["months"]) == ("owner", "quarter", [], [], [], [])

  async def test_an_unknown_or_repeated_period_falls_back_to_ytd(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await new_team(session, user, kind="byra")
    assert (await client.get("/byra/kpi", params={"period": "decade"})).json()["data"]["preset"] == "ytd"
    assert (await client.get("/byra/kpi?period=month&period=quarter")).json()["data"]["preset"] == "ytd"

  @pytest.mark.needs_stub("api.closing.service.year_end_chain_entry_ids")
  async def test_selects_the_companies_chips_of_the_roster(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user, kind="byra")
    c1 = await make_company(session, user, name="Alpha AB", active=False, team_id=team_id)
    await make_company(session, user, name="Beta AB", active=False, team_id=team_id)
    data = (await client.get("/byra/kpi", params={"companies": f"{c1},,{uuid4()}"})).json()["data"]
    assert data["selectedIds"] == [str(c1)]
    assert [r["companyId"] for r in data["rows"]] == [str(c1)]
