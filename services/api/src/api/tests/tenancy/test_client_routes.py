"""Ports of the byrå client list's route tests (tenancy.api.05, ported early by tenancy.delta.01):

- src/app/api/clients/[companyId]/client-number/__tests__/route.test.ts (7)
- src/app/api/clients/bank-switch/remind/__tests__/route.test.ts (9)

Accounted mocked getByraMembership and the Supabase clients; here the byrå team, its client companies and the
caller's memberships are rows in the migrated database. RLS's companies_update (user_is_company_admin) is the
route's explicit check. The switch campaign and its mails are banking's (lib/bank-feed), mocked as Accounted mocked
them. The refusals that name a BANK_SWITCH_* code are behind the pin until platform's structured-errors delta
registers those codes.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import make_company, new_team
from api.transactions import service as banking
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BANK_SWITCH_CODES = ("files", "src/lib/errors/structured-errors.ts", "the BANK_SWITCH_* codes join the registry with platform's delta")


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def client_company(session: AsyncSession, user: User, team_id: UUID, role: str, name: str = "Klienten AB") -> UUID:
  return await make_company(session, user, name=name, role=role, active=False, team_id=team_id)


async def stored_number(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT byra_client_number FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()


# ── PUT /clients/{company_id}/client-number ──────────────────────────────────────────────────────────────────


@dataclass
class Byra:
  team_id: UUID
  client_id: UUID


@pytest_asyncio.fixture
async def byra(session: AsyncSession, user: User) -> Byra:
  team_id = await new_team(session, user, kind="byra", role="admin")
  return Byra(team_id, await client_company(session, user, team_id, "admin"))


class TestPutClientNumber:
  async def test_answers_401_without_a_session(self, app: FastAPI, session: AsyncSession, byra: Byra) -> None:
    response = await anonymous(app, "PUT", f"/clients/{byra.client_id}/client-number", json={"client_number": "1042"})
    assert response.status_code == 401
    assert await stored_number(session, byra.client_id) is None

  async def test_answers_403_outside_every_byra_team_and_for_a_plain_byra_member(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, active=False)
    response = await client.put(f"/clients/{company_id}/client-number", json={"client_number": "1042"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"

    team_id = await new_team(session, user, kind="byra", role="member")
    client_id = await client_company(session, user, team_id, "admin")
    response = await client.put(f"/clients/{client_id}/client-number", json={"client_number": "1042"})
    assert response.status_code == 403
    assert await stored_number(session, client_id) is None

  async def test_answers_400_for_a_body_that_is_not_one_line_of_at_most_40_characters(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    for body in [{}, {"client_number": 1042}, {"client_number": "x" * 41}, {"client_number": "a\nb"}]:
      response = await client.put(f"/clients/{byra.client_id}/client-number", json=body)
      assert response.status_code == 400, body
    response = await client.put(f"/clients/{byra.client_id}/client-number", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert await stored_number(session, byra.client_id) is None

  async def test_answers_404_for_a_malformed_id_and_for_a_company_that_is_not_one_of_the_teams_clients(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, byra: Byra
  ) -> None:
    response = await client.put("/clients/nope/client-number", json={"client_number": "1042"})
    assert response.status_code == 404

    own = await make_company(session, user, active=False)
    other_team = await new_team(session, user, kind="byra", role="owner", name="Andra byrån")
    other_client = await client_company(session, user, other_team, "admin")
    archived = await client_company(session, user, byra.team_id, "owner")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    for company_id in (own, other_client, archived):
      response = await client.put(f"/clients/{company_id}/client-number", json={"client_number": "1042"})
      assert response.status_code == 404
      assert response.json()["error"]["code"] == "NOT_FOUND"
      assert await stored_number(session, company_id) is None

  async def test_answers_403_when_rls_matches_no_row_on_the_update(self, client: httpx.AsyncClient, session: AsyncSession, user: User, byra: Byra) -> None:
    client_id = await client_company(session, user, byra.team_id, "member")
    response = await client.put(f"/clients/{client_id}/client-number", json={"client_number": "1042"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert await stored_number(session, client_id) is None

  async def test_stores_the_trimmed_number_on_the_caller_session_and_answers_it(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    response = await client.put(f"/clients/{byra.client_id}/client-number", json={"client_number": "  1042 "})
    assert response.status_code == 200
    assert response.json()["data"] == {"company_id": str(byra.client_id), "client_number": "1042"}
    assert await stored_number(session, byra.client_id) == "1042"

  async def test_clears_the_number_for_an_empty_string_or_null(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    for value in ["   ", None]:
      await session.execute(text("UPDATE companies SET byra_client_number = '7' WHERE id = :c"), {"c": byra.client_id})
      response = await client.put(f"/clients/{byra.client_id}/client-number", json={"client_number": value})
      assert response.status_code == 200
      assert response.json()["data"]["client_number"] is None
      assert await stored_number(session, byra.client_id) is None


# ── POST /clients/bank-switch/remind ─────────────────────────────────────────────────────────────────────────


def pending_state() -> dict[str, Any]:
  return {
    "state": "pending",
    "pending": [{"connection_id": "c", "bank_name": "SEB"}],
    "uncovered": [],
    "open_payments": 0,
    "deadline": "2026-11-09",
    "days_left": 10,
    "passed": False,
    "urgent": True,
  }


@dataclass
class Campaign:
  team_id: UUID
  client_a: str
  client_b: str
  on: bool = True
  mails: bool = True
  states: dict[str, dict[str, Any]] = field(default_factory=dict)
  state_calls: list[list[str]] = field(default_factory=list)
  nudge: dict[str, Any] = field(default_factory=lambda: {"outcome": "sent", "recipients": 2, "last_sent_at": None})
  nudges: list[dict[str, Any]] = field(default_factory=list)


@pytest_asyncio.fixture
async def campaign(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Campaign:
  team_id = await new_team(session, user, kind="byra", role="member")
  client_a = str(await client_company(session, user, team_id, "member", name="Klient A AB"))
  client_b = str(await client_company(session, user, team_id, "viewer", name="Klient B AB"))
  fake = Campaign(team_id, client_a, client_b, states={client_a: pending_state(), client_b: pending_state()})

  async def switch_states_for_companies(_session: AsyncSession, company_ids: list[str] | None, *, now: Any = None) -> dict[str, dict[str, Any]]:
    assert now is not None
    fake.state_calls.append(list(company_ids or []))
    return fake.states

  async def send_byra_nudge(_session: AsyncSession, *, company_id: str, state: dict[str, Any] | None, now: Any = None) -> dict[str, Any]:
    fake.nudges.append({"company_id": company_id, "state": state})
    return fake.nudge

  monkeypatch.setattr(banking, "switch_campaign", lambda: {"on": True, "deadline": "2026-11-09"} if fake.on else {"on": False, "deadline": None})
  monkeypatch.setattr(banking, "switch_mails_enabled", lambda: fake.mails)
  monkeypatch.setattr(banking, "switch_states_for_companies", switch_states_for_companies)
  monkeypatch.setattr(banking, "send_byra_nudge", send_byra_nudge)
  return fake


class TestRemindBankSwitch:
  async def test_answers_401_without_a_session(self, app: FastAPI, campaign: Campaign) -> None:
    response = await anonymous(app, "POST", "/clients/bank-switch/remind", json={"company_id": campaign.client_a})
    assert response.status_code == 401
    assert campaign.nudges == []

  async def test_answers_403_for_a_user_outside_every_byra_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, active=False)
    response = await client.post("/clients/bank-switch/remind", json={"company_id": str(company_id)})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"

  async def test_answers_400_for_a_body_naming_both_a_company_and_all_or_neither(self, client: httpx.AsyncClient, campaign: Campaign) -> None:
    assert (await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a, "all": True})).status_code == 400
    assert (await client.post("/clients/bank-switch/remind", json={})).status_code == 400
    assert (await client.post("/clients/bank-switch/remind", json={"company_id": "nope"})).status_code == 400
    assert campaign.nudges == []

  @behind_pin(*BANK_SWITCH_CODES)
  async def test_refuses_with_a_clear_code_while_the_campaign_or_its_mails_are_off(self, client: httpx.AsyncClient, campaign: Campaign) -> None:
    campaign.on = False
    response = await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "BANK_SWITCH_CAMPAIGN_OFF"
    campaign.on = True
    campaign.mails = False
    response = await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "BANK_SWITCH_MAILS_OFF"
    assert campaign.nudges == []

  async def test_answers_404_for_a_company_that_is_not_one_of_the_teams_clients_and_403_where_the_caller_is_only_a_viewer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, campaign: Campaign
  ) -> None:
    other = await make_company(session, user, active=False)
    assert (await client.post("/clients/bank-switch/remind", json={"company_id": str(other)})).status_code == 404
    response = await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_b})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert campaign.nudges == []

  async def test_mails_one_client_and_answers_the_outcome(self, client: httpx.AsyncClient, campaign: Campaign) -> None:
    response = await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})
    assert response.status_code == 200
    assert response.json()["data"] == {"outcome": "sent", "recipients": 2}
    assert campaign.state_calls == [[campaign.client_a]]
    assert campaign.nudges == [{"company_id": campaign.client_a, "state": pending_state()}]

  async def test_answers_429_with_the_last_send_inside_the_cooldown_and_409_when_nothing_is_pending(
    self, client: httpx.AsyncClient, campaign: Campaign
  ) -> None:
    await self._refusals(client, campaign)

  @behind_pin(*BANK_SWITCH_CODES)
  async def test_the_refusals_carry_their_bank_switch_codes(self, client: httpx.AsyncClient, campaign: Campaign) -> None:
    campaign.nudge = {"outcome": "recently_sent", "recipients": 0, "last_sent_at": "2026-10-10T07:30:00Z"}
    response = await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "BANK_SWITCH_RECENTLY_SENT"
    campaign.nudge = {"outcome": "not_pending", "recipients": 0, "last_sent_at": None}
    response = await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "BANK_SWITCH_NOT_PENDING"
    campaign.nudge = {"outcome": "no_recipient", "recipients": 0, "last_sent_at": None}
    assert (await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})).status_code == 422
    campaign.nudge = {"outcome": "failed", "recipients": 1, "last_sent_at": None}
    assert (await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})).status_code == 502

  @staticmethod
  async def _refusals(client: httpx.AsyncClient, campaign: Campaign) -> None:
    """What holds before the codes are registered: each refusal names its code and the cooldown its last send."""
    campaign.nudge = {"outcome": "recently_sent", "recipients": 0, "last_sent_at": "2026-10-10T07:30:00Z"}
    error = (await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})).json()["error"]
    assert error["code"] == "BANK_SWITCH_RECENTLY_SENT"
    assert error["details"]["last_sent_at"] == "2026-10-10T07:30:00Z"
    campaign.nudge = {"outcome": "not_pending", "recipients": 0, "last_sent_at": None}
    error = (await client.post("/clients/bank-switch/remind", json={"company_id": campaign.client_a})).json()["error"]
    assert error["code"] == "BANK_SWITCH_NOT_PENDING"
    assert "details" not in error

  async def test_mails_every_client_the_caller_may_write_to_that_has_not_switched_and_sums_the_outcomes(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, campaign: Campaign
  ) -> None:
    await session.execute(text("UPDATE company_members SET role = 'admin' WHERE company_id = :c AND user_id = :u"), {"c": campaign.client_b, "u": user.id})
    campaign.states = {campaign.client_a: pending_state(), campaign.client_b: {**pending_state(), "state": "done", "pending": []}}
    response = await client.post("/clients/bank-switch/remind", json={"all": True})
    assert response.status_code == 200
    assert response.json()["data"] == {"sent": 1, "recently_sent": 0, "no_recipient": 0, "not_pending": 1, "failed": 0}
    assert len(campaign.nudges) == 1
    assert sorted(campaign.state_calls[0]) == sorted([campaign.client_a, campaign.client_b])

  async def test_skips_clients_the_caller_may_only_view_in_the_bulk_send(self, client: httpx.AsyncClient, campaign: Campaign) -> None:
    response = await client.post("/clients/bank-switch/remind", json={"all": True})
    assert response.json()["data"]["sent"] == 1
    assert campaign.state_calls == [[campaign.client_a]]
