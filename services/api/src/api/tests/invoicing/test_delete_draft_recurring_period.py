"""Port of src/lib/invoices/__tests__/delete-draft-invoice-recurring-period.test.ts (9 cases, invoicing.delta.08).

crm#1285: a recurring schedule advances period_start when it spawns a draft. Removing that draft before it was issued
(hard delete when unnumbered, makulering when numbered) must give the schedule its period back, or the next run bills
the period after it and skips this one. The TS's queued mock answers are real rows; its update-filter assertions (the
compare-and-set) are cases where the filter decides.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.invoices import drafts
from api.invoices.drafts import delete_draft_invoice
from api.invoices.recurring_draft_period import restore_schedule_period_for_removed_draft, spawning_schedule_of
from api.models import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Books:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def draft(self, **columns: Any) -> str:
    return str(await insert_invoice(self.session, self.company, self.user.id, **columns))

  async def schedule(self, invoice_id: str | None, *, period_start: date | None = date(2026, 12, 1), interval_months: int = 1) -> str:
    customer = await insert_customer(self.session, self.company, self.user.id)
    row = await self.session.execute(
      text("""
        INSERT INTO recurring_invoice_schedules
          (company_id, user_id, customer_id, name, day_of_month, next_run_date, period_start, interval_months, last_invoice_id)
        VALUES (:c, :u, :cu, 'Retainer', 1, '2026-12-15', :p, :n, CAST(:i AS uuid)) RETURNING id::text
      """),
      {"c": self.company, "u": self.user.id, "cu": customer, "p": period_start, "n": interval_months, "i": invoice_id},
    )
    return str(row.scalar_one())

  async def period(self, schedule_id: str) -> str | None:
    value = (await self.session.execute(text("SELECT period_start FROM recurring_invoice_schedules WHERE id = :id"), {"id": schedule_id})).scalar_one()
    return None if value is None else value.isoformat()

  async def last_invoice(self, schedule_id: str) -> str | None:
    return (await self.session.execute(text("SELECT last_invoice_id::text FROM recurring_invoice_schedules WHERE id = :id"), {"id": schedule_id})).scalar_one()

  async def delete(self, invoice_id: str) -> Any:
    return await delete_draft_invoice(self.session, company_id=self.company, user_id=self.user.id, invoice_id=invoice_id)

  async def trigger(self, table: str, event: str, body: str) -> None:
    """A row trigger for this test's transaction only: the write the TS's queued answer made come back empty or failed."""
    await self.session.execute(text(f"CREATE FUNCTION pg_temp.fault() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body} END $$"))
    await self.session.execute(text(f"CREATE TRIGGER aaa_fault BEFORE {event} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.fault()"))


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


class TestDeleteDraftInvoiceGivesARecurringScheduleItsPeriodBack:
  async def test_reads_the_spawning_schedule_with_the_invoice_before_the_delete_nulls_last_invoice_id(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await books.draft()
    schedule = await books.schedule(invoice)
    seen: list[Any] = []

    async def spy(session: AsyncSession, company_id: Any, invoice_id: str) -> dict[str, Any] | None:
      seen.append(await spawning_schedule_of(session, company_id, invoice_id))
      return seen[-1]

    monkeypatch.setattr(drafts, "spawning_schedule_of", spy)
    await books.delete(invoice)
    assert seen == [{"id": schedule, "period_start": date(2026, 12, 1), "interval_months": 1}]
    assert await books.last_invoice(schedule) is None

  async def test_an_unnumbered_draft_that_is_hard_deleted_steps_period_start_back_one_interval(self, books: Books) -> None:
    invoice = await books.draft()
    schedule = await books.schedule(invoice)
    bystander = await books.schedule(None)
    result = await books.delete(invoice)
    assert (result.ok, result.outcome) == (True, "deleted")
    assert await books.period(schedule) == "2026-11-01"
    assert await books.period(bystander) == "2026-12-01"

    # Compare-and-set: only the period read with the invoice, and only while no later run took last_invoice_id.
    args: dict[str, Any] = {"company_id": books.company, "invoice_id": invoice, "outcome": "deleted"}
    read = {"id": schedule, "period_start": date(2026, 12, 1), "interval_months": 1}
    assert await restore_schedule_period_for_removed_draft(books.session, schedule=read, **args) is False
    later = await books.schedule(await books.draft())
    assert await restore_schedule_period_for_removed_draft(books.session, schedule={**read, "id": later}, **args) is False
    assert (await books.period(schedule), await books.period(later)) == ("2026-11-01", "2026-12-01")

  async def test_a_numbered_draft_that_is_makulerad_steps_the_period_back_too_pinned_to_this_invoice(self, books: Books) -> None:
    invoice = await books.draft(invoice_number="021")
    schedule = await books.schedule(invoice)
    result = await books.delete(invoice)
    assert (result.ok, result.outcome, result.invoice_number) == (True, "cancelled", "021")
    assert await books.period(schedule) == "2026-11-01"
    assert await books.last_invoice(schedule) == invoice

    later = await books.schedule(await books.draft())
    read = {"id": later, "period_start": date(2026, 12, 1), "interval_months": 1}
    assert (
      await restore_schedule_period_for_removed_draft(books.session, company_id=books.company, invoice_id=invoice, schedule=read, outcome="cancelled") is False
    )
    assert await books.period(later) == "2026-12-01"

  async def test_steps_a_quarterly_schedule_back_a_whole_quarter(self, books: Books) -> None:
    invoice = await books.draft()
    schedule = await books.schedule(invoice, period_start=date(2027, 1, 1), interval_months=3)
    await books.delete(invoice)
    assert await books.period(schedule) == "2026-10-01"

  async def test_leaves_schedules_alone_for_a_draft_no_schedule_spawned_last(self, books: Books) -> None:
    schedule = await books.schedule(await books.draft())
    result = await books.delete(await books.draft())
    assert (result.ok, result.outcome) == (True, "deleted")
    assert await books.period(schedule) == "2026-12-01"

  async def test_leaves_a_schedule_without_a_period_alone(self, books: Books) -> None:
    invoice = await books.draft()
    schedule = await books.schedule(invoice, period_start=None)
    assert (await books.delete(invoice)).ok is True
    assert await books.period(schedule) is None

  async def test_never_touches_the_schedule_when_the_draft_could_not_be_removed(self, books: Books) -> None:
    invoice = await books.draft()
    schedule = await books.schedule(invoice)
    # Finalized concurrently: nothing deleted.
    await books.trigger("invoices", "DELETE", "RETURN NULL;")
    result = await books.delete(invoice)
    assert (result.ok, result.code) == (False, "INVOICE_CANCEL_RACE")
    assert await books.period(schedule) == "2026-12-01"

  async def test_never_touches_the_schedule_for_an_invoice_that_is_not_a_draft(self, books: Books) -> None:
    invoice = await books.draft(status="sent", invoice_number="021")
    schedule = await books.schedule(invoice)
    result = await books.delete(invoice)
    assert (result.ok, result.code) == (False, "INVOICE_DELETE_NOT_DRAFT")
    assert await books.period(schedule) == "2026-12-01"

  async def test_a_failed_restore_never_fails_the_removal_itself(self, books: Books) -> None:
    invoice = await books.draft()
    schedule = await books.schedule(invoice)
    await books.trigger("recurring_invoice_schedules", "UPDATE OF period_start", "RAISE EXCEPTION 'boom';")
    result = await books.delete(invoice)
    assert (result.ok, result.outcome) == (True, "deleted")
    assert await books.period(schedule) == "2026-12-01"
