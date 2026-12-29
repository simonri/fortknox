"""Port of src/lib/bolaget/__tests__/beneficial-owner-filed.test.ts (2) and of services.test.ts's confirmBeneficialOwners (2: a company as
owner, owners the conclusion contradicts), with the assessment's writes and view on real rows. The register itself is replaced."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import today_iso_stockholm
from api.corporate import people, share_register
from api.corporate.beneficial_owners import (
  BENEFICIAL_OWNER_FILING_URL,
  beneficial_owner_reminder_key,
  confirm_beneficial_owners,
  load_beneficial_owner_view,
  with_filed,
)
from api.models.user import User
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.fixtures.pg import scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  """Anna and Cia with 60 and 40 % of the votes, Bo AB with none."""

  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID, parties: dict[str, str]) -> None:
    self.session, self.parties = session, parties
    self.anna, self.cia, self.bo = parties
    self.ctx = OperationContext(session=session, company_id=company_id, user_id=user_id, log=structlog.get_logger())

  async def confirm(self, *owners: str, on: str = "2026-06-01", dry_run: bool = False, **overrides: Any) -> OperationOutcome:
    input_ = {
      "assessed_on": on,
      "conclusion": "owners_identified" if owners else "no_beneficial_owner",
      "owners": [{"party_id": party_id} for party_id in owners],
      "family_aggregation_checked": True,
      "control_agreements": False,
      **overrides,
    }
    return await confirm_beneficial_owners(self.ctx, input_, dry_run=dry_run)

  async def rows(self, sql: str) -> list[Any]:
    return list((await self.session.execute(text(sql), {"c": self.ctx.company_id})).all())

  async def roles(self) -> list[tuple[str, date | None, date | None]]:
    found = await self.rows("SELECT party_id, valid_from, valid_to FROM company_roles WHERE company_id = :c AND role = 'verklig_huvudman'")
    return sorted((self.parties[str(r.party_id)], r.valid_from, r.valid_to) for r in found)

  async def complete(self, source_key: str) -> None:
    await self.session.execute(text("UPDATE deadlines SET is_completed = true WHERE source_key = :k"), {"k": source_key})


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  parties: dict[str, str] = {}
  for name, kind in (("Anna Ek", "person"), ("Cia Ek", "person"), ("Bo AB", "company")):
    sql = "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, :n, :k) RETURNING id"
    parties[str(await scalar(session, sql, c=company, u=user.id, n=name, k=kind))] = name
  world = World(session, company, user.id, parties)
  known = {party_id: {"party_id": party_id, "name": name, "kind": "company" if name == "Bo AB" else "person"} for party_id, name in parties.items()}

  async def load_register_parties(_session: Any, _company_id: UUID, ids: list[str]) -> dict[str, Any]:
    return {party_id: known[party_id] for party_id in ids if party_id in known}

  async def load_share_register_data(_ctx: Any, as_of: str | None = None) -> Any:
    holders = [
      {"party_id": world.anna, "votes": 600, "votes_pct": 60, "capital_pct": 55.5},
      {"party_id": world.cia, "votes": 400, "votes_pct": 40, "capital_pct": 44.5},
    ]
    return {"as_of": as_of or today_iso_stockholm(), "summary": {"total_shares": 1000, "total_votes": 1000, "holders": holders}, "parties": known}

  monkeypatch.setattr(people, "load_register_parties", load_register_parties)
  monkeypatch.setattr(share_register, "load_share_register_data", load_share_register_data)
  return world


class TestWithFiled:
  async def test_marks_a_changed_assessment_filed_when_its_reminder_is_done(self, world: World) -> None:
    first = (await world.confirm(world.anna)).data
    second = (await world.confirm(world.anna, on="2026-07-01")).data
    assert (first["changed"], second["changed"]) == (True, False)
    await world.complete(first["deadline_source_key"])
    latest, earlier = (await load_beneficial_owner_view(world.ctx))["assessments"]
    assert earlier["filed"] is True
    assert "filed" not in latest

  async def test_leaves_a_changed_assessment_unfiled_while_its_reminder_is_open_and_reads_nothing_without_changes(
    self, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await world.confirm(world.anna)
    (assessment,) = (await load_beneficial_owner_view(world.ctx))["assessments"]
    assert assessment["filed"] is False
    monkeypatch.setattr("api.corporate.repository.completed_source_keys", None)
    unchanged = {"beneficial_owner_assessment_id": "a-2", "changed": False}
    assert await with_filed(world.ctx, [unchanged]) == [unchanged]


class TestConfirm:
  """No TS case in this chunk (services.test.ts is corporate.api.05's)."""

  async def test_records_the_assessment_the_roles_and_the_reminder_to_file(self, world: World) -> None:
    outcome = await world.confirm(world.anna, world.cia, basis="  ", family_note=" Syskon ")
    assert outcome.ok and outcome.created
    assessment_id = outcome.data["beneficial_owner_assessment_id"]
    ((assessed_on, basis, owners, family_note, changed),) = await world.rows(
      "SELECT assessed_on, basis, owners, family_note, changed FROM beneficial_owner_assessments WHERE company_id = :c"
    )
    assert (assessed_on, basis, family_note, changed) == (date(2026, 6, 1), "Aktieboken per 2026-06-01", "Syskon", True)
    assert owners[0] == {
      "party_id": world.anna,
      "name": "Anna Ek",
      "extent": "60 % av rösterna och 55,5 % av kapitalet genom eget ägande.",
      "control": "votes",
      "votes_pct": 60,
      "capital_pct": 55.5,
    }
    assert await world.roles() == [("Anna Ek", date(2026, 6, 1), None), ("Cia Ek", date(2026, 6, 1), None)]
    assert len(outcome.data["added_role_ids"]) == 2
    assert outcome.data["deadline_source_key"] == beneficial_owner_reminder_key(assessment_id)
    ((due, status, priority, notes),) = await world.rows("SELECT due_date, status, priority, notes FROM deadlines WHERE company_id = :c")
    assert (due.isoformat(), status, priority) == (today_iso_stockholm(), "action_needed", "important")
    assert notes.endswith(BENEFICIAL_OWNER_FILING_URL)

  async def test_ends_the_role_of_one_who_is_no_longer_an_owner_the_day_before(self, world: World) -> None:
    await world.confirm(world.anna, world.cia)
    outcome = await world.confirm(world.anna, on="2026-07-01")
    assert (outcome.data["changed"], len(outcome.data["ended_role_ids"]), outcome.data["added_role_ids"]) == (True, 1, [])
    assert await world.roles() == [("Anna Ek", date(2026, 6, 1), None), ("Cia Ek", date(2026, 6, 1), date(2026, 6, 30))]
    # Never before it began.
    await world.confirm(on="2026-05-01")
    assert await world.roles() == [("Anna Ek", date(2026, 6, 1), date(2026, 6, 1)), ("Cia Ek", date(2026, 6, 1), date(2026, 6, 30))]

  async def test_previews_without_writing(self, world: World) -> None:
    outcome = await world.confirm(world.anna, dry_run=True)
    assert outcome.dry_run
    assert (outcome.preview["adds"], outcome.preview["ends"], outcome.preview["files_with_bolagsverket"]) == ([world.anna], [], True)
    assert (await world.roles(), await world.rows("SELECT 1 FROM beneficial_owner_assessments WHERE company_id = :c")) == ([], [])

  async def test_refuses_the_future_a_company_an_unknown_party_and_a_conclusion_its_owners_contradict(self, world: World) -> None:
    assert (await world.confirm(world.anna, on="2999-01-01")).code == "BOLAGET_DATES_INVALID"
    company = await world.confirm(world.bo)
    assert (company.code, company.message_sv) == (
      "BENEFICIAL_OWNER_INVALID",
      "Bo AB är ett företag. En verklig huvudman är alltid en fysisk person.",
    )
    assert (await world.confirm("00000000-0000-4000-8000-000000000000")).code == "BOLAGET_PARTY_NOT_FOUND"
    assert (await world.confirm(world.anna, conclusion="no_beneficial_owner")).code == "BENEFICIAL_OWNER_INVALID"
    assert (await world.confirm(conclusion="owners_identified")).code == "BENEFICIAL_OWNER_INVALID"

  async def test_the_record_stands_without_the_reminder_and_a_refused_write_leaves_nothing(self, world: World) -> None:
    await refuse_writes(world.session, "deadlines")
    assert (await world.confirm(world.anna)).ok
    await refuse_writes(world.session, "company_roles")
    outcome = await world.confirm(world.anna, world.cia, on="2026-07-01")
    assert (outcome.ok, outcome.code) == (False, "UNKNOWN_ERROR")
    assert len(await world.rows("SELECT 1 FROM beneficial_owner_assessments WHERE company_id = :c")) == 1


class TestView:
  """No TS case in this chunk (services.test.ts is corporate.api.05's)."""

  async def test_compares_the_proposal_with_the_confirmed_set_of_the_day(self, world: World) -> None:
    view = await load_beneficial_owner_view(world.ctx)
    assert ([o["name"] for o in view["proposal"]["owners"]], view["confirmed"], view["differs"]) == (["Anna Ek", "Cia Ek"], [], True)
    assert view["filing_url"] == BENEFICIAL_OWNER_FILING_URL
    await world.confirm(world.anna, world.cia)
    view = await load_beneficial_owner_view(world.ctx)
    assert (sorted(c["name"] for c in view["confirmed"]), view["differs"]) == (["Anna Ek", "Cia Ek"], False)
    assert view["confirmed"][0]["valid_from"] == "2026-06-01"
    assert (await load_beneficial_owner_view(world.ctx, "2026-05-31"))["confirmed"] == []
