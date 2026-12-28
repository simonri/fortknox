"""Port of tests/pg/invoice-reminders-outcome-and-grants.pg.test.ts: a failed row says whether its outcome is unknown, a
reservation is stamped, a send that never finished is swept to failed with an unknown outcome, and the daily run reads
only the companies and invoices it may remind. The three RPCs are api.invoices.reminders_gather's reads.

Not ported, no client database role (PLAN 4.1 step 4): the three "runs for the service role only" cases, the grants on
invoice_reminders and the owner's refused direct writes. The three functions have no caller but the cron, and no route
takes a ledger write; the owner's read stays, through the ORM's company scope."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.invoices import reminders_gather
from api.models.invoicing import InvoiceReminder
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_user, refused, scalar, seed_company
from api.tests.invoicing.conftest import insert_invoice, invoice_row, upsert_settings
from api.tests.invoicing.reminders_world import Logged
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_invoice(
  session: AsyncSession, s: Seeded, *, invoice_date: date = date(2026, 11, 2), due_date: date = date(2026, 12, 2), status: str = "sent"
) -> UUID:
  return await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status=status,
    invoice_number=f"F-{uuid4()}",
    customer_id=None,
    invoice_date=invoice_date,
    due_date=due_date,
    subtotal=Decimal(1000),
    vat_amount=Decimal(250),
    total=Decimal(1250),
    creation_complete=True,
  )


async def insert_reminder(session: AsyncSession, s: Seeded, invoice: UUID, *, sent: bool = False, reserved_ago: timedelta = timedelta()) -> UUID:
  return await scalar(
    session,
    """INSERT INTO invoice_reminders (invoice_id, user_id, company_id, reminder_level, email_to, mode, status, sent_at, reserved_at)
       VALUES (:i, :u, :c, 1, 'kund@example.se', 'approved', :status, :sent_at, :reserved_at) RETURNING id""",
    i=invoice,
    u=s.user_id,
    c=s.company_id,
    status="sent" if sent else "reserved",
    sent_at=datetime.now(UTC) if sent else None,
    reserved_at=datetime.now(UTC) - reserved_ago,
  )


async def reminder_row(session: AsyncSession, reminder: UUID) -> dict[str, Any]:
  row = await session.execute(
    text("SELECT status, outcome_unknown, error_code, failed_at, reserved_at FROM invoice_reminders WHERE id = :id"), {"id": reminder}
  )
  return dict(row.mappings().one())


async def turn_on(session: AsyncSession, s: Seeded, **values: Any) -> None:
  await upsert_settings(session, s.company_id, s.user_id, **{"send_invoice_reminders": True, "is_sandbox": False, **values})


async def mark_reset_source(session: AsyncSession, s: Seeded) -> None:
  """Make the company the archived source of a migration reset (last: its rows go immutable)."""
  replacement = await insert_company(session, s.user_id)
  await session.execute(
    text("""
      INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
      VALUES (:s, :r, 'owner confirmed archive and replace for the test', '{}', '{}')
    """),
    {"s": s.company_id, "r": replacement},
  )


async def test_stamps_a_new_reservation_and_keeps_the_outcome_on_failed_rows_alone(session: AsyncSession) -> None:
  s = await seed_company(session)
  reminder = await scalar(
    session,
    """INSERT INTO invoice_reminders (invoice_id, user_id, company_id, reminder_level, email_to, mode)
       VALUES (:i, :u, :c, 1, 'kund@example.se', 'approved') RETURNING id""",
    i=await seed_invoice(session, s),
    u=s.user_id,
    c=s.company_id,
  )
  row = await reminder_row(session, reminder)
  assert isinstance(row["reserved_at"], datetime)
  assert row["outcome_unknown"] is None

  async with refused(session) as r:
    await session.execute(text("UPDATE invoice_reminders SET outcome_unknown = true WHERE id = :id"), {"id": reminder})
  assert r.sqlstate == "23514"
  await session.execute(text("UPDATE invoice_reminders SET status = 'failed', failed_at = now(), outcome_unknown = false WHERE id = :id"), {"id": reminder})

  # A refused row is taken back for the next attempt, on the same row.
  taken = await scalar(
    session,
    """UPDATE invoice_reminders SET status = 'reserved', reserved_at = now(), failed_at = NULL, error_code = NULL, outcome_unknown = NULL
       WHERE id = :id AND status = 'failed' AND outcome_unknown = false RETURNING id""",
    id=reminder,
  )
  assert taken == reminder
  row = await reminder_row(session, reminder)
  assert (row["status"], row["outcome_unknown"]) == ("reserved", None)


async def test_the_sweep_fails_a_reservation_older_than_the_cutoff_with_an_unknown_outcome_and_nothing_else(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
  @asynccontextmanager
  async def opened() -> AsyncIterator[AsyncSession]:
    yield session

  monkeypatch.setattr(reminders_gather, "AsyncSessionMaker", opened)
  s = await seed_company(session)
  stuck = await insert_reminder(session, s, await seed_invoice(session, s), reserved_ago=timedelta(minutes=20))
  running = await insert_reminder(session, s, await seed_invoice(session, s), reserved_ago=timedelta(minutes=1))
  sent = await insert_reminder(session, s, await seed_invoice(session, s), sent=True, reserved_ago=timedelta(hours=2))
  # An archived migration-reset source keeps its rows exactly as they are.
  source = await seed_company(session)
  source_stuck = await insert_reminder(session, source, await seed_invoice(session, source), reserved_ago=timedelta(minutes=20))
  await mark_reset_source(session, source)

  log = Logged()
  assert await reminders_gather._sweep_interrupted_reminders(datetime.now(UTC), log) == 1  # ty: ignore[invalid-argument-type]
  assert [fields for _, _, fields in log.lines] == [{"companyId": str(s.company_id), "swept": 1}]

  swept = await reminder_row(session, stuck)
  assert (swept["status"], swept["outcome_unknown"], swept["error_code"]) == ("failed", True, "SEND_INTERRUPTED")
  assert isinstance(swept["failed_at"], datetime)
  for untouched, status in ((running, "reserved"), (sent, "sent"), (source_stuck, "reserved")):
    row = await reminder_row(session, untouched)
    assert (row["status"], row["outcome_unknown"]) == (status, None)


class TestBatchCompanies:
  @staticmethod
  async def listed(session: AsyncSession) -> dict[str, dict[str, Any]]:
    return {row["company_id"]: row for row in await reminders_gather._batch_companies(session)}

  async def test_visits_the_active_companies_with_reminders_on_never_an_archived_reset_or_sandbox_one(self, session: AsyncSession) -> None:
    active, off, archived, sandbox, source = [await seed_company(session) for _ in range(5)]
    for s in (active, archived, source):
      await turn_on(session, s)
    await turn_on(session, off, send_invoice_reminders=False)
    await turn_on(session, sandbox, is_sandbox=True)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived.company_id})
    await mark_reset_source(session, source)

    companies = await self.listed(session)
    assert str(active.company_id) in companies
    for name, skipped in {"off": off, "archived": archived, "sandbox": sandbox, "source": source}.items():
      assert str(skipped.company_id) not in companies, name

  async def test_says_whether_the_person_who_turned_automatic_sending_on_is_still_an_owner_or_administrator(self, session: AsyncSession) -> None:
    by_owner, by_demoted = await seed_company(session), await seed_company(session)
    demoted = await insert_user(session)
    await insert_company_member(session, by_demoted.company_id, demoted, "member")
    for s, person in ((by_owner, by_owner.user_id), (by_demoted, demoted)):
      await turn_on(session, s)
      await session.execute(
        text("UPDATE company_settings SET reminders_automatic_at = now(), reminders_automatic_by = :p WHERE company_id = :c"), {"p": person, "c": s.company_id}
      )

    companies = await self.listed(session)
    answers = [(row["automatic_by_admin"], row["reminders_automatic_by"]) for row in (companies[str(s.company_id)] for s in (by_owner, by_demoted))]
    assert answers == [(True, str(by_owner.user_id)), (False, str(demoted))]


async def test_reads_the_invoices_dated_since_reminders_went_on_and_older_ones_that_already_hold_a_reminder(session: AsyncSession) -> None:
  s = await seed_company(session)
  since_turn_on = await seed_invoice(session, s, invoice_date=date(2026, 11, 1), due_date=date(2026, 12, 1))
  # Before the turn-on day, due later, and paid: none of them is read.
  await seed_invoice(session, s, invoice_date=date(2026, 10, 1), due_date=date(2026, 11, 1))
  before_reminded = await seed_invoice(session, s, invoice_date=date(2026, 10, 1), due_date=date(2026, 11, 1))
  await insert_reminder(session, s, before_reminded, sent=True)
  await seed_invoice(session, s, due_date=date(2026, 12, 10))
  paid = await seed_invoice(session, s, due_date=date(2026, 12, 1), status="paid")
  assert (await invoice_row(session, paid))["status"] == "paid"

  async def candidates(enabled_on: str | None) -> list[str]:
    return await reminders_gather._candidate_invoice_ids(session, s.company_id, "2026-12-02", enabled_on)

  assert sorted(await candidates("2026-11-01")) == sorted([str(since_turn_on), str(before_reminded)])
  # Without a turn-on day only the invoices on the ladder are read.
  assert await candidates(None) == [str(before_reminded)]


async def test_an_owner_reads_the_companys_reminders_and_another_companys_owner_does_not(session: AsyncSession) -> None:
  s, other = await seed_company(session), await seed_company(session)
  reminder = await insert_reminder(session, s, await seed_invoice(session, s), sent=True)
  read = select(InvoiceReminder.status, InvoiceReminder.outcome_unknown).where(InvoiceReminder.id == reminder)
  async with company_scope(session, s.user_id, s.company_id):
    assert [tuple(row) for row in await session.execute(read)] == [("sent", None)]
  async with company_scope(session, other.user_id, other.company_id):
    assert (await session.execute(read)).all() == []
