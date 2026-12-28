"""Port of src/lib/invoices/__tests__/recurring-schedule-claim.test.ts (11 cases). The TS read the filters of the queued
requests; here each write runs on a schedule row, and the row is read back. A write that fails is one the database
refuses."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from api.invoices.recurring_schedule_claim import (
  RunSessions,
  claim_recurring_schedule_run,
  hold_recurring_schedule_run,
  release_recurring_schedule_run,
  schedule_records_invoice,
)
from api.invoices.recurring_schedule_run import sessions_beside
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, refuse
from api.tests.invoicing.test_recurring_routes import insert_schedule
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LAST_RUN = datetime(2026, 10, 1, 6, tzinfo=UTC)
CLAIM_TS = datetime(2026, 11, 10, 7, tzinfo=UTC)
HOLD_TS = CLAIM_TS + timedelta(milliseconds=1)
TABLE = "recurring_invoice_schedules"


class Schedules:
  """One schedule, and a neighbour of the same company that no write may touch."""

  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session = session
    self.user = user
    self.sessions: RunSessions = sessions_beside(session)
    self.neighbour: dict[str, Any] = {}

  async def make(self, last_run_at: datetime | None = LAST_RUN) -> dict[str, Any]:
    company = await make_company(self.session, self.user)
    customer = await insert_customer(self.session, company, self.user.id)
    ids = [await insert_schedule(self.session, company, self.user, customer, last_run_at=last_run_at) for _ in range(2)]
    self.neighbour = await self.row({"id": ids[1]})
    return {"id": str(ids[0]), "company_id": str(company), "last_run_at": last_run_at}

  async def row(self, schedule: Mapping[str, Any]) -> dict[str, Any]:
    result = await self.session.execute(
      text(f"SELECT id, last_run_at, last_run_warning, last_invoice_id FROM {TABLE} WHERE id = CAST(:id AS uuid)"), {"id": str(schedule["id"])}
    )
    return dict(result.mappings().one())

  async def state(self, schedule: Mapping[str, Any]) -> tuple[datetime | None, str | None]:
    assert await self.row(self.neighbour) == self.neighbour
    row = await self.row(schedule)
    return row["last_run_at"], row["last_run_warning"]


@pytest_asyncio.fixture
async def schedules(session: AsyncSession, user: User) -> Schedules:
  return Schedules(session, user)


class TestClaimRecurringScheduleRun:
  async def test_claims_by_comparing_last_run_at_with_the_value_read(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    assert await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS) is True
    assert await schedules.state(schedule) == (CLAIM_TS, None)

  async def test_claims_a_schedule_that_never_ran_on_last_run_at_is_null(self, schedules: Schedules) -> None:
    schedule = await schedules.make(last_run_at=None)
    assert await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS) is True
    assert await schedules.state(schedule) == (CLAIM_TS, None)

  async def test_loses_the_claim_when_no_row_still_holds_the_value_read(self, schedules: Schedules) -> None:
    never_ran = await schedules.make(last_run_at=None)
    assert await claim_recurring_schedule_run(schedules.sessions, never_ran, CLAIM_TS) is True
    assert await claim_recurring_schedule_run(schedules.sessions, never_ran, HOLD_TS) is False
    assert await schedules.state(never_ran) == (CLAIM_TS, None)

    ran = await schedules.make()
    assert await claim_recurring_schedule_run(schedules.sessions, {**ran, "last_run_at": LAST_RUN - timedelta(days=30)}, CLAIM_TS) is False
    assert await schedules.state(ran) == (LAST_RUN, None)

  async def test_throws_when_the_claim_write_fails(self, schedules: Schedules) -> None:
    schedule = await schedules.make(last_run_at=None)
    async with refuse(schedules.session, TABLE, "UPDATE"):
      with pytest.raises(RuntimeError, match="connection reset"):
        await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS)

  async def test_writes_the_extra_columns_in_the_same_update_as_the_claim(self, schedules: Schedules) -> None:
    schedule = await schedules.make(last_run_at=None)
    await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS, {"last_run_warning": "held"})
    assert await schedules.state(schedule) == (CLAIM_TS, "held")


class TestReleaseRecurringScheduleRun:
  async def test_restores_the_last_run_at_read_with_the_extra_fields_only_while_the_row_holds_this_claim(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS)
    await release_recurring_schedule_run(schedules.sessions, schedule, HOLD_TS, {"last_run_warning": "y"})
    assert await schedules.state(schedule) == (CLAIM_TS, None)
    await release_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS, {"last_run_warning": "x"})
    assert await schedules.state(schedule) == (LAST_RUN, "x")

  async def test_from_a_hold_gives_the_run_back_only_while_the_row_holds_the_given_token_and_answers_whether_it_did(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS)
    assert await hold_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS, HOLD_TS, "held") == "held"
    async with refuse(schedules.session, TABLE, "UPDATE"):
      assert await release_recurring_schedule_run(schedules.sessions, schedule, HOLD_TS) is False
    assert await release_recurring_schedule_run(schedules.sessions, schedule, HOLD_TS, {"last_run_warning": "x"}) is True
    assert await schedules.state(schedule) == (LAST_RUN, "x")
    assert await release_recurring_schedule_run(schedules.sessions, schedule, HOLD_TS) is False


class TestHoldRecurringScheduleRun:
  async def test_moves_the_claim_on_to_the_hold_with_the_held_warning_only_while_this_run_holds_the_claim(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS)
    assert await hold_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS, HOLD_TS, "held") == "held"
    assert await schedules.state(schedule) == (HOLD_TS, "held")

  async def test_answers_moved_when_no_row_matched_and_unknown_when_the_write_failed(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    # The record moved last_run_at off the claim, so the claim alone tells a landed record from a run still to be held.
    assert await hold_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS, HOLD_TS, "held") == "moved"
    await claim_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS)
    async with refuse(schedules.session, TABLE, "UPDATE"):
      assert await hold_recurring_schedule_run(schedules.sessions, schedule, CLAIM_TS, HOLD_TS, "held") == "unknown"
    assert await schedules.state(schedule) == (CLAIM_TS, None)


class TestScheduleRecordsInvoice:
  async def test_reads_the_schedule_back_for_this_runs_invoice_written_there_only_by_this_runs_record(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    invoice = await insert_invoice(schedules.session, schedule["company_id"], schedules.user.id)
    await schedules.session.execute(text(f"UPDATE {TABLE} SET last_invoice_id = :i WHERE id = CAST(:id AS uuid)"), {"i": invoice, "id": schedule["id"]})
    assert await schedule_records_invoice(schedules.sessions, schedule, str(invoice)) is True
    assert await schedules.state(schedule) == (LAST_RUN, None)

  async def test_answers_false_when_the_schedule_names_another_invoice_or_when_the_read_fails(self, schedules: Schedules) -> None:
    schedule = await schedules.make()
    first, second = [await insert_invoice(schedules.session, schedule["company_id"], schedules.user.id) for _ in range(2)]
    await schedules.session.execute(text(f"UPDATE {TABLE} SET last_invoice_id = :i WHERE id = CAST(:id AS uuid)"), {"i": first, "id": schedule["id"]})
    assert await schedule_records_invoice(schedules.sessions, schedule, str(second)) is False

    @asynccontextmanager
    async def down() -> AsyncIterator[AsyncSession]:
      raise RuntimeError("connection reset")
      yield schedules.session

    assert await schedule_records_invoice(down, schedule, str(first)) is False
