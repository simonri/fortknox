"""Ports of src/lib/deadlines/__tests__/completion.test.ts and removal.test.ts."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.deadlines import completion
from api.deadlines.completion import list_deadlines, set_deadline_completion, summarize_deadline
from api.deadlines.removal import remove_deadline
from api.models.user import User
from api.tests.tax.conftest import Clock, Database, utc
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

UNKNOWN_ID = "6f1c0a52-3b7e-4c1d-9a8e-2b4d5e6f7a80"
FILED_AT = "2026-11-02T08:00:00Z"


def vanish_after_the_read(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, statement: str, deadline_id: str) -> None:
  """The row goes away between the read and the write."""
  execute = session.execute

  async def racing(sql: Any, *args: Any, **kwargs: Any) -> Any:
    if statement in str(sql):
      await execute(text("DELETE FROM deadlines WHERE id = CAST(:id AS uuid)"), {"id": deadline_id})
    return await execute(sql, *args, **kwargs)

  monkeypatch.setattr(session, "execute", racing)


@pytest.mark.asyncio
class TestSetDeadlineCompletion:
  async def test_ticks_an_open_deadline_off_and_stamps_completed_at(self, session: AsyncSession, db: Database, company: UUID) -> None:
    customer = await db.customer(company)
    deadline = await db.deadline(company, customer_id=customer, due_time="14:30:00", status="overdue")
    outcome = await set_deadline_completion(session, company, deadline, is_completed=True, dry_run=False)
    assert outcome.ok and outcome.data.changed
    assert outcome.data.deadline["is_completed"] is True and outcome.data.deadline["completed_at"]
    assert (outcome.data.deadline["customer"], outcome.data.deadline["due_time"]) == ({"id": customer, "name": "Kund AB"}, "14:30:00")
    # The stored status is the filing flow's and the nightly job's, not this tick's.
    assert outcome.data.deadline["status"] == "overdue"

  async def test_puts_a_completed_deadline_back_and_clears_completed_at(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company, is_completed=True, completed_at=FILED_AT)
    outcome = await set_deadline_completion(session, company, deadline, is_completed=False, dry_run=False)
    assert outcome.data.changed
    assert (outcome.data.deadline["is_completed"], outcome.data.deadline["completed_at"]) == (False, None)

  async def test_writes_nothing_when_already_completed_and_keeps_its_completed_at(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company, is_completed=True, completed_at=FILED_AT)
    outcome = await set_deadline_completion(session, company, deadline, is_completed=True, dry_run=False)
    assert outcome.ok and not outcome.data.changed
    row = await db.one("deadlines", deadline)
    assert row is not None and row["completed_at"] == utc(FILED_AT)

  async def test_flips_the_state_when_none_is_named(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company)
    states = [(await set_deadline_completion(session, company, deadline, dry_run=False)).data.deadline["is_completed"] for _ in range(2)]
    assert states == [True, False]

  async def test_is_not_found_in_another_company_or_once_dismissed(self, session: AsyncSession, db: Database, user: User, company: UUID) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    foreign = await db.deadline(other)
    dismissed = await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14", dismissed_at=FILED_AT)
    for deadline in (foreign, dismissed, UNKNOWN_ID):
      outcome = await set_deadline_completion(session, company, deadline, is_completed=True, dry_run=False)
      assert (outcome.ok, outcome.code, outcome.details) == (False, "DEADLINE_NOT_FOUND", {"deadline_id": deadline})
    row = await db.one("deadlines", foreign)
    assert row is not None and not row["is_completed"]

  async def test_is_not_found_for_an_id_that_is_not_a_uuid_before_any_read(
    self, session: AsyncSession, company: UUID, broken_statement: Callable[[str], None]
  ) -> None:
    broken_statement("deadlines")
    assert (await set_deadline_completion(session, company, "deadline-1", dry_run=False)).code == "DEADLINE_NOT_FOUND"

  async def test_is_not_found_when_the_row_went_away_between_the_read_and_the_write(
    self, session: AsyncSession, db: Database, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    deadline = await db.deadline(company)
    vanish_after_the_read(monkeypatch, session, "UPDATE deadlines SET is_completed", deadline)
    assert (await set_deadline_completion(session, company, deadline, dry_run=False)).code == "DEADLINE_NOT_FOUND"

  async def test_hands_a_database_failure_on_as_unknown_error(
    self, session: AsyncSession, db: Database, company: UUID, broken_statement: Callable[[str], None]
  ) -> None:
    deadline = await db.deadline(company)
    broken_statement("UPDATE deadlines")
    outcome = await set_deadline_completion(session, company, deadline, dry_run=False)
    assert outcome.code == "UNKNOWN_ERROR" and outcome.error is not None

  async def test_previews_without_writing(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    outcome = await set_deadline_completion(session, company, deadline, is_completed=True, dry_run=True)
    assert outcome.dry_run and outcome.preview == {
      "deadline_id": deadline,
      "title": "moms_monthly 2026-10",
      "due_date": "2026-12-14",
      "tax_deadline_type": "moms_monthly",
      "tax_period": "2026-10",
      "current": {"is_completed": False, "completed_at": None},
      "is_completed": True,
      "effect": "mark_completed",
    }
    row = await db.one("deadlines", deadline)
    assert row is not None and not row["is_completed"]

  async def test_previews_an_already_completed_deadline_as_unchanged(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company, is_completed=True, completed_at=FILED_AT)
    outcome = await set_deadline_completion(session, company, deadline, is_completed=True, dry_run=True)
    assert outcome.preview["effect"] == "unchanged"


@pytest.mark.asyncio
class TestADeadlineSkatteverketConfirmedThroughTheConnection:
  async def confirmed(self, db: Database, company: UUID) -> str:
    return await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14", status="confirmed", is_completed=True, completed_at=FILED_AT)

  async def test_is_never_put_back_through_a_machine_door_on_the_dry_run_too(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await self.confirmed(db, company)
    for dry_run in (True, False):
      outcome = await set_deadline_completion(session, company, deadline, is_completed=False, dry_run=dry_run, protect_confirmed=True)
      assert (outcome.code, outcome.details) == ("DEADLINE_CONFIRMED_BY_SKATTEVERKET", {"deadline_id": deadline})
    row = await db.one("deadlines", deadline)
    assert row is not None and row["is_completed"]

  async def test_can_still_be_put_back_by_a_person_in_the_dashboard(self, session: AsyncSession, db: Database, company: UUID) -> None:
    outcome = await set_deadline_completion(session, company, await self.confirmed(db, company), is_completed=False, dry_run=False)
    assert outcome.ok and outcome.data.changed

  async def test_asking_a_machine_door_to_complete_it_again_is_a_no_op(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await self.confirmed(db, company)
    outcome = await set_deadline_completion(session, company, deadline, is_completed=True, dry_run=False, protect_confirmed=True)
    assert outcome.ok and not outcome.data.changed


class TestSummarizeDeadline:
  ROW = {"id": UNKNOWN_ID, "title": "Moms", "due_date": "2026-11-16", "deadline_type": "tax", "priority": "important", "source": "system"}

  def test_calls_an_open_deadline_past_its_date_overdue_and_the_due_date_itself_on_time(self) -> None:
    row = {**self.ROW, "is_completed": False}
    late = summarize_deadline(row, "2026-11-17")
    assert (late["overdue"], late["days_until_due"]) == (True, -1)
    on_the_day = summarize_deadline(row, "2026-11-16")
    assert (on_the_day["overdue"], on_the_day["days_until_due"]) == (False, 0)

  def test_never_calls_a_completed_deadline_overdue_whatever_the_stored_status_says(self) -> None:
    summary = summarize_deadline({**self.ROW, "is_completed": True, "status": "overdue"}, "2026-11-17")
    assert summary["overdue"] is False
    assert "status" not in summary


@pytest.mark.asyncio
class TestListDeadlines:
  @pytest_asyncio.fixture
  async def rows(self, db: Database, user: User, company: UUID, clock: Clock) -> dict[str, str]:
    other = await make_company(db.session, user, name="Annat AB", active=False)
    await db.deadline(other, title="annat bolag")
    return {
      "late": await db.deadline(company, due_date="2026-11-01", status="upcoming"),
      "next": await db.deadline(company, due_date="2026-12-01", due_time="09:15:00"),
      "done": await db.deadline(company, due_date="2026-11-10", is_completed=True),
      "dismissed": await db.deadline(company, due_date="2026-11-11", dismissed_at=FILED_AT),
    }

  @pytest.mark.parametrize(("status", "expected"), [("open", ["late", "next"]), ("completed", ["done"]), ("all", ["late", "done", "next"])])
  async def test_lists_by_due_date_and_never_the_dismissed(
    self, session: AsyncSession, company: UUID, rows: dict[str, str], status: Any, expected: list[str]
  ) -> None:
    outcome = await list_deadlines(session, company, status=status, limit=completion.DEADLINE_LIST_DEFAULT_LIMIT)
    assert [d["deadline_id"] for d in outcome.data["deadlines"]] == [rows[name] for name in expected]
    assert outcome.data["has_more"] is False

  async def test_narrows_by_due_date_and_says_when_more_match_than_the_limit(self, session: AsyncSession, company: UUID, rows: dict[str, str]) -> None:
    outcome = await list_deadlines(session, company, status="all", due_from="2026-11-05", due_to="2026-12-01", limit=1)
    assert [d["deadline_id"] for d in outcome.data["deadlines"]] == [rows["done"]]
    assert outcome.data["has_more"] is True
    late = await list_deadlines(session, company, status="open", due_to="2026-11-30", limit=5)
    assert [(d["overdue"], d["days_until_due"]) for d in late.data["deadlines"]] == [(True, -16)]

  async def test_hands_a_database_failure_on_as_unknown_error(self, session: AsyncSession, company: UUID) -> None:
    outcome = await list_deadlines(session, company, status="all", due_from="inte ett datum", limit=5)
    assert outcome.code == "UNKNOWN_ERROR"


@pytest.mark.asyncio
class TestRemoveDeadline:
  async def test_deletes_a_deadline_added_by_hand(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline, kept = await db.deadline(company), await db.deadline(company)
    outcome = await remove_deadline(session, company, deadline, dry_run=False)
    assert outcome.data == {"deadline_id": deadline, "title": "Möte med revisorn", "source": "user", "effect": "deleted"}
    assert await db.one("deadlines", deadline) is None
    assert await db.one("deadlines", kept) is not None

  async def test_dismisses_a_generated_deadline_instead_of_deleting_it(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14")
    outcome = await remove_deadline(session, company, deadline, dry_run=False)
    assert outcome.data["effect"] == "dismissed"
    row = await db.one("deadlines", deadline)
    assert row is not None and row["dismissed_at"] is not None

  async def test_removes_a_ticked_off_deadline_too(self, session: AsyncSession, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company, is_completed=True, completed_at=FILED_AT)
    assert (await remove_deadline(session, company, deadline, dry_run=False)).ok
    assert await db.one("deadlines", deadline) is None

  async def test_a_dry_run_says_what_would_happen_and_writes_nothing(self, session: AsyncSession, db: Database, company: UUID) -> None:
    generated, own = await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14"), await db.deadline(company)
    previews = [(await remove_deadline(session, company, d, dry_run=True)).preview for d in (generated, own)]
    assert previews[0] == {
      "deadline_id": generated,
      "title": "f_skatt 2026-12",
      "due_date": "2026-12-14",
      "tax_deadline_type": "f_skatt",
      "tax_period": "2026-12",
      "source": "system",
      "is_completed": False,
      "effect": "dismissed",
    }
    assert previews[1]["effect"] == "deleted"
    rows = [await db.one("deadlines", d) for d in (generated, own)]
    assert all(row is not None and row["dismissed_at"] is None for row in rows)

  async def test_is_not_found_for_another_companys_one_already_removed_or_a_malformed_id(
    self, session: AsyncSession, db: Database, user: User, company: UUID
  ) -> None:
    foreign = await db.deadline(await make_company(session, user, name="Annat AB", active=False))
    dismissed = await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14", dismissed_at=FILED_AT)
    for deadline in (foreign, dismissed, "deadline-1"):
      outcome = await remove_deadline(session, company, deadline, dry_run=False)
      assert (outcome.code, outcome.details) == ("DEADLINE_NOT_FOUND", {"deadline_id": deadline})
    assert await db.one("deadlines", foreign) is not None

  @pytest.mark.parametrize("source", ["system", "user"])
  async def test_a_row_that_vanished_between_the_read_and_the_write_is_not_found(
    self, session: AsyncSession, db: Database, company: UUID, monkeypatch: pytest.MonkeyPatch, source: str
  ) -> None:
    deadline = await db.deadline(company, source=source)
    vanish_after_the_read(monkeypatch, session, "SET dismissed_at" if source == "system" else "DELETE FROM deadlines WHERE id = CAST(CAST", deadline)
    assert (await remove_deadline(session, company, deadline, dry_run=False)).code == "DEADLINE_NOT_FOUND"

  @pytest.mark.parametrize("statement", ["FROM deadlines d LEFT JOIN", "DELETE FROM deadlines"])
  async def test_a_failed_read_or_write_is_a_failure(
    self, session: AsyncSession, db: Database, company: UUID, broken_statement: Callable[[str], None], statement: str
  ) -> None:
    deadline = await db.deadline(company)
    broken_statement(statement)
    outcome = await remove_deadline(session, company, deadline, dry_run=False)
    assert outcome.code == "UNKNOWN_ERROR" and outcome.error is not None
