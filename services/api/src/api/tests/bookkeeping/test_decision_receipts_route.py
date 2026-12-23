"""Port of src/app/api/bookkeeping/journal-entries/[id]/decision-receipts/__tests__/route.test.ts (11): what "Därför
bokades den så" renders for one verifikat.

The route's own cases (401, a malformed id, no such verifikat, the private headers) run here. What get_booking_why_data
answers (the newest decision in full, ten compact others and the total, the people and their byrå, decisions null when
they could not be read) is agent's getBookingWhyData, a stub until it lands: those cases need it and seed real rows.
The TS's 'still answers 200 without names when the service client cannot be created' has no counterpart (no service
client), and its two 'looks the people up' / 'skips the lookup' cases are read off the names answered."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import service as operations
from api.accounts.chart_seed import seed_chart_of_accounts
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.engine import commit_entry
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period
from api.tests.fixtures.pg import DEFAULT_LINES, Seeded, insert_draft_journal_entry, insert_lines
from api.tests.tenancy.conftest import new_team
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

WHY = "api.agent.service.get_booking_why_data"
ENTRY = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def url(entry_id: Any) -> str:
  return f"/bookkeeping/journal-entries/{entry_id}/decision-receipts"


class TestRoute:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", url(ENTRY))).status_code == 401

  async def test_returns_400_for_an_id_that_is_not_a_uuid_before_any_query(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    read = answers(monkeypatch, operations, "get_booking_why_data")
    res = await client.get(url("not-a-uuid"))
    assert (res.status_code, error_code(res)) == (400, "VALIDATION_ERROR")
    assert res.json()["error"]["details"] == {"field": "id", "message": "Journal entry id must be a UUID."}
    assert read == []

  async def test_returns_404_when_the_entry_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    read = answers(monkeypatch, operations, "get_booking_why_data", None)
    res = await client.get(url(ENTRY))
    assert (res.status_code, error_code(res)) == (404, "JOURNAL_ENTRY_NOT_FOUND")
    assert "hittas" in res.json()["error"]["message"]
    assert [call[:2] for call in read] == [(company, ENTRY)]

  async def test_answers_the_why_data_private_and_uncached(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    data = {"entry": {"id": ENTRY, "status": "posted"}, "decisions": None, "people": {}}
    answers(monkeypatch, operations, "get_booking_why_data", data)
    res = await client.get(url(ENTRY))
    assert res.status_code == 200
    assert res.json() == {"data": data}
    assert res.headers["cache-control"] == "private, no-store"

  async def test_returns_500_when_the_entry_read_fails(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, operations, "get_booking_why_data", RuntimeError("boom"))
    assert (await client.get(url(ENTRY))).status_code == 500


async def posted(session: AsyncSession, user: User, company: UUID, actor: CommitActor | None = None) -> UUID:
  """A committed verifikat, by the user or by `actor`."""
  period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
  await seed_chart_of_accounts(session, company, "aktiebolag")
  draft = await insert_draft_journal_entry(session, Seeded(user.id, company, period))
  await insert_lines(session, draft, DEFAULT_LINES)
  await run_with_actor(actor or CommitActor(type="user"), lambda: commit_entry(session, str(company), str(user.id), str(draft)))
  return draft


async def decision(session: AsyncSession, company: UUID, entry: UUID, resolved_by: UUID, created_at: datetime) -> UUID:
  """One receipt: a rule's suggestion accepted for the verifikat."""
  row_id = uuid4()
  proposal = {"debit_account": "5410", "credit_account": "1930", "vat_treatment": "standard_25"}
  suggestion = {"source": "rule", "source_id": "rule:r1", "rank": 0, "proposal": proposal, "confidence": 0.92, "matches_final": True}
  final = {"journal_entry_id": str(entry), "booking": None, "account": "5410", "vat_treatment": "standard_25", "lines": []}
  await session.execute(
    text("""
      INSERT INTO suggestion_log (id, company_id, kind, suggestions, acted_on, final, outcome, actor_type, resolved_by, created_at)
      VALUES (:id, :c, 'bank_line', CAST(:s AS jsonb), 0, CAST(:f AS jsonb), 'accepted', 'user', :u, :at)
    """),
    {"id": row_id, "c": company, "s": json.dumps([suggestion]), "f": json.dumps(final), "u": resolved_by, "at": created_at},
  )
  return row_id


@pytest.mark.needs_stub(WHY)
class TestWhyData:
  async def test_returns_the_entry_its_newest_decision_in_full_and_the_named_person(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    entry = await posted(session, user, company)
    await decision(session, company, entry, user.id, datetime(2026, 10, 12, 9, tzinfo=UTC))
    data = (await client.get(url(entry))).json()["data"]
    assert (data["entry"]["status"], data["entry"]["user_id"]) == ("posted", str(user.id))
    assert (data["decisions"]["total"], data["decisions"]["others"]) == (1, [])
    latest = data["decisions"]["latest"]
    assert (latest["outcome"], latest["chosen"]["source"], latest["booked"]["voucher"]) == ("accepted", "rule", "A1")
    assert set(data["people"]) == {str(user.id)}

  async def test_sends_a_samlingsverifikat_as_its_newest_decision_ten_compact_others_and_the_total(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    entry = await posted(session, user, company)
    newest = datetime(2026, 10, 30, 9, tzinfo=UTC)
    ids = [await decision(session, company, entry, user.id, newest - timedelta(days=i)) for i in range(12)]
    decisions = (await client.get(url(entry))).json()["data"]["decisions"]
    assert decisions["total"] == 12
    assert decisions["latest"]["receipt_id"] == str(ids[0])
    assert len(decisions["others"]) == 10
    # The others carry only what the list renders.
    assert set(decisions["others"][0]) == {"decided_at", "decided_by", "source"}
    assert decisions["others"][0]["decided_by"] == {"actor_type": "user", "user_id": str(user.id), "label": None}

  @pytest.mark.parametrize(("kind", "source", "byra"), [("byra", "team", True), ("byra", "direct", False), ("personal", "team", False)])
  async def test_names_the_byra_only_for_a_member_through_a_team_that_is_a_byra(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, kind: str, source: str, byra: bool
  ) -> None:
    entry = await posted(session, user, company)
    team = await new_team(session, user, kind=kind, name="Siffror AB")
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team, "c": company})
    await session.execute(text("UPDATE company_members SET source = :s WHERE company_id = :c AND user_id = :u"), {"s": source, "c": company, "u": user.id})
    data = (await client.get(url(entry))).json()["data"]
    assert data["decisions"] == {"latest": None, "others": [], "total": 0}
    person = data["people"][str(user.id)]
    assert (person["byra"], person["byra_name"]) == (byra, "Siffror AB" if byra else None)

  async def test_answers_decisions_null_not_none_when_the_receipts_could_not_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    entry = await posted(session, user, company)
    await session.execute(text("ALTER TABLE suggestion_log RENAME TO suggestion_log_unreadable"))
    res = await client.get(url(entry))
    assert res.status_code == 200
    assert res.json()["data"]["decisions"] is None

  @pytest.mark.parametrize(("actor", "named"), [(CommitActor(type="api_key", label="Zapier"), True), (CommitActor(type="system"), False)])
  async def test_names_the_person_an_api_key_booked_for_and_nobody_for_the_system(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, actor: CommitActor, named: bool
  ) -> None:
    entry = await posted(session, user, company, actor)
    data = (await client.get(url(entry))).json()["data"]
    assert data["entry"]["committed_actor_type"] == actor.type
    assert (str(user.id) in data["people"]) is named
