"""Port of tests/pg/supplier-invoice-overdue-cron.pg.test.ts: update_overdue_supplier_invoices() (now the
supplier_invoices.update_overdue actor's api.supplier_invoices.jobs.update_overdue_supplier_invoices) with its fixes
in 20260607120000 (paid and credit notes skipped), 20260727160000 (the symmetric un-flip) and 20260924204244
(migration-reset archives skipped) and 20261101120100 (the Swedish day).

The backfill block replayed migration 20260607120000 whole, which also put back an old function body. Its two data
UPDATEs are run verbatim here; the function body is the port's and is never replaced, so nothing has to be restored.
Dates are pinned far in the past or future, so the result does not depend on the day the suite runs.
"""

from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest
from api.supplier_invoices.jobs import update_overdue_supplier_invoices
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = date(2000, 1, 1)
FUTURE = date(2999, 1, 1)

# The data half of 20260607120000_supplier_invoice_overdue_skip_paid_and_credit_notes.sql, verbatim.
BACKFILL = (
  """
  UPDATE public.supplier_invoices
  SET status = 'registered',
      updated_at = NOW()
  WHERE status = 'overdue'
    AND COALESCE(is_credit_note, false) = true
  """,
  """
  UPDATE public.supplier_invoices
  SET status = 'paid',
      paid_at = COALESCE(paid_at, NOW()),
      updated_at = NOW()
  WHERE status = 'overdue'
    AND COALESCE(is_credit_note, false) = false
    AND remaining_amount <= 0.005
  """,
)

_seq = 0


async def seed_invoice(
  session: AsyncSession,
  *,
  status: str,
  due_date: date,
  total: int,
  remaining: int,
  paid_amount: int = 0,
  is_credit_note: bool = False,
  approved_at: datetime | None = None,
  company: tuple[UUID, UUID] | None = None,
) -> UUID:
  global _seq
  if company is None:
    s = await seed_company(session)
    company = (s.user_id, s.company_id)
  user_id, company_id = company
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": user_id, "c": company_id},
  )
  _seq += 1
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date, status, currency,
         subtotal, vat_amount, total, paid_amount, remaining_amount, paid_at, vat_treatment, reverse_charge, is_credit_note, approved_at)
      VALUES (:id, :u, :c, :s, :n, :number, :d, :d, :d, :status, 'SEK', :total, 0, :total, :paid, :remaining, NULL, 'standard_25', false, :credit,
              :approved_at)
    """),
    {
      "id": invoice_id,
      "u": user_id,
      "c": company_id,
      "s": supplier_id,
      "n": _seq,
      "number": f"LF-{_seq}",
      "d": due_date,
      "status": status,
      "total": total,
      "paid": paid_amount,
      "remaining": remaining,
      "credit": is_credit_note,
      "approved_at": approved_at,
    },
  )
  return invoice_id


async def status_of(session: AsyncSession, invoice_id: UUID) -> str:
  return (await session.execute(text("SELECT status FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()


class TestUpdateOverdueSupplierInvoices:
  async def test_marks_a_genuinely_unpaid_past_due_invoice_overdue(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="approved", due_date=PAST, total=1000, remaining=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "overdue"

  async def test_never_marks_a_credit_note_overdue(self, session: AsyncSession) -> None:
    # How the credit routes create a credit note: resting at 'credited', fully settled, due long past.
    invoice_id = await seed_invoice(session, status="credited", due_date=PAST, total=1000, remaining=0, is_credit_note=True)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "credited"

  async def test_never_marks_a_fully_paid_invoice_overdue(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="approved", due_date=PAST, total=1000, remaining=0, paid_amount=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "approved"

  async def test_leaves_not_yet_due_invoices_untouched(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="approved", due_date=FUTURE, total=1000, remaining=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "approved"


class TestUnFlip:
  async def test_returns_an_overdue_invoice_to_registered_once_the_due_date_is_no_longer_past(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="overdue", due_date=FUTURE, total=1000, remaining=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "registered"

  async def test_returns_it_to_approved_when_it_had_been_attested(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="overdue", due_date=FUTURE, total=1000, remaining=1000, approved_at=datetime(2026, 1, 1, 8))
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "approved"

  async def test_leaves_a_still_past_due_invoice_on_overdue(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="overdue", due_date=PAST, total=1000, remaining=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "overdue"

  async def test_does_not_resurrect_a_settled_invoice(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="paid", due_date=FUTURE, total=1000, remaining=0, paid_amount=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "paid"

  async def test_is_a_no_op_on_an_overdue_row_with_nothing_left_to_pay(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="overdue", due_date=FUTURE, total=1000, remaining=0, paid_amount=1000)
    await update_overdue_supplier_invoices(session)
    assert await status_of(session, invoice_id) == "overdue"


class TestMigrationResetArchive:
  async def test_skips_the_frozen_archive_and_still_flips_every_other_company(self, session: AsyncSession) -> None:
    archive = await seed_company(session)
    replacement = await seed_company(session)
    archived_id = await seed_invoice(session, status="approved", due_date=PAST, total=1000, remaining=1000, company=(archive.user_id, archive.company_id))
    # The reset row goes in last: the archive refuses writes once it exists.
    await session.execute(
      text("""
        INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
        VALUES (:source, :replacement, 'pg-real overdue cron test of a reset source', '{}'::jsonb, '{}'::jsonb)
      """),
      {"source": archive.company_id, "replacement": replacement.company_id},
    )
    live_id = await seed_invoice(session, status="approved", due_date=PAST, total=1000, remaining=1000)

    await update_overdue_supplier_invoices(session)

    assert await status_of(session, live_id) == "overdue"
    assert await status_of(session, archived_id) == "approved"


class TestTheFlipReadsTheSwedishDay:
  async def test_leaves_the_due_date_itself_flips_the_day_after_it_and_unflips_a_due_date_moved_to_today(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    attested = datetime(2031, 1, 1, tzinfo=UTC)

    async def row(status: str, due: date) -> UUID:
      return await seed_invoice(session, status=status, due_date=due, total=100, remaining=100, approved_at=attested, company=(s.user_id, s.company_id))

    due_today = await row("approved", date(2031, 6, 15))
    due_yesterday = await row("approved", date(2031, 6, 14))
    moved_to_today = await row("overdue", date(2031, 6, 15))

    # withSwedishToday: the stand-in lives in the test's transaction and rolls back with it.
    await session.execute(
      text("CREATE OR REPLACE FUNCTION public.stockholm_today() RETURNS date LANGUAGE sql STABLE AS $function$ SELECT '2031-06-15'::date $function$")
    )
    await update_overdue_supplier_invoices(session)

    assert await status_of(session, due_today) == "approved"
    assert await status_of(session, due_yesterday) == "overdue"
    assert await status_of(session, moved_to_today) == "approved"


class TestOverdueBackfill:
  async def test_has_nothing_left_to_revert_for_credit_notes(self, session: AsyncSession) -> None:
    # supplier_invoices_credit_note_not_payable keeps a credit note out of the payable lifecycle at the row level.
    async with refused(session) as refusal:
      await seed_invoice(session, status="overdue", due_date=PAST, total=1000, remaining=0, is_credit_note=True)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "supplier_invoices_credit_note_not_payable")

  async def test_marks_a_fully_paid_invoice_stuck_on_overdue_as_paid_and_stamps_paid_at(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="overdue", due_date=PAST, total=1000, remaining=0, paid_amount=1000)
    for statement in BACKFILL:
      await session.execute(text(statement))
    row = (await session.execute(text("SELECT status, paid_at FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert row.status == "paid"
    assert row.paid_at is not None

  async def test_leaves_a_genuinely_overdue_unpaid_invoice_on_overdue(self, session: AsyncSession) -> None:
    invoice_id = await seed_invoice(session, status="overdue", due_date=PAST, total=1000, remaining=1000)
    for statement in BACKFILL:
      await session.execute(text(statement))
    assert await status_of(session, invoice_id) == "overdue"
