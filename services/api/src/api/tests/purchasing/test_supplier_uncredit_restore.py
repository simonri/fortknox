"""Port of src/lib/supplier-invoices/__tests__/uncredit-restore.test.ts (8): "Ångra kreditering" returns the original to
the status its own facts give (crm#2165). Whether it was attested is one of those facts, and approved_at is the only mark
of it: an invoice that was never attested goes back to 'registered' and waits for attest, whether or not its registration
verifikat is posted.

The TS asserted the update payloads of a queued double; here the rows are real and read back.
"""

import datetime as dt
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.models.user import User
from api.supplier_invoices.manage import restored_after_uncredit, uncredit_supplier_invoice
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, rows
from sqlalchemy.ext.asyncio import AsyncSession

NOW = dt.datetime(2026, 11, 23, 10, tzinfo=dt.UTC)
BOOKED = {"total": 1000, "due_date": "2026-12-31", "registration_journal_entry_id": "je-registration"}
ATTESTED_AT = "2026-11-20T09:00:00Z"
ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
CREDIT_ID = "22222222-2222-4222-8222-222222222222"


class TestRestoredAfterUncreditNothingPaid:
  def test_a_booked_invoice_that_was_never_attested_returns_to_registered(self) -> None:
    assert restored_after_uncredit({**BOOKED, "approved_at": None}, [], NOW) == {"status": "registered", "remaining_amount": 1000}

  def test_an_attested_invoice_returns_to_approved(self) -> None:
    assert restored_after_uncredit({**BOOKED, "approved_at": ATTESTED_AT}, [], NOW)["status"] == "approved"

  def test_an_attested_invoice_the_books_do_not_have_yet_still_returns_to_approved_as_the_overdue_cron_un_flips_it(self) -> None:
    unbooked = {**BOOKED, "registration_journal_entry_id": None, "approved_at": ATTESTED_AT}
    assert restored_after_uncredit(unbooked, [], NOW)["status"] == "approved"

  def test_past_its_due_date_it_returns_to_overdue_attested_or_not(self) -> None:
    due = {**BOOKED, "due_date": "2026-11-01"}
    assert restored_after_uncredit({**due, "approved_at": None}, [], NOW)["status"] == "overdue"
    assert restored_after_uncredit({**due, "approved_at": ATTESTED_AT}, [], NOW)["status"] == "overdue"


class TestRestoredAfterUncreditPaid:
  def test_payments_decide_never_the_attest(self) -> None:
    unattested = {**BOOKED, "approved_at": None}
    assert restored_after_uncredit(unattested, [{"amount": 400}], NOW) == {"status": "partially_paid", "remaining_amount": 600}
    assert restored_after_uncredit(unattested, [{"amount": 1000}], NOW) == {"status": "paid", "remaining_amount": 0}


@pytest.mark.asyncio
class TestUncreditSupplierInvoice:
  async def run(self, session: AsyncSession, company: UUID, user: User, *, dry_run: bool = False, **overrides: Any) -> OperationOutcome:
    """The credit note has no verifikat, so no storno is posted: this is about the status the original gets back."""
    supplier = await insert_supplier(session, company, user.id)
    shared: dict[str, Any] = {"supplier_id": supplier, "status": "credited", "total": 1000, "remaining_amount": 0, "due_date": dt.date(2099, 12, 31)}
    entry = await posted_entry(session, company, user)
    await insert_si(session, company, user.id, id=ORIGINAL_ID, registration_journal_entry_id=entry, **shared, **overrides)
    await insert_si(
      session,
      company,
      user.id,
      id=CREDIT_ID,
      supplier_invoice_number="KREDIT-LF-001",
      is_credit_note=True,
      credited_invoice_id=ORIGINAL_ID,
      **shared,
    )
    ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))
    return await uncredit_supplier_invoice(ctx, ORIGINAL_ID, dry_run=dry_run)

  async def stored(self, session: AsyncSession, company: UUID) -> dict[str, tuple[str, Decimal]]:
    found = await rows(session, "SELECT id, status, remaining_amount FROM supplier_invoices WHERE company_id = :c", c=company)
    return {str(r["id"]): (r["status"], r["remaining_amount"]) for r in found}

  async def test_writes_a_never_attested_invoice_back_as_registered_so_it_waits_for_attest(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await self.run(session, company, user)).ok
    assert await self.stored(session, company) == {ORIGINAL_ID: ("registered", Decimal(1000)), CREDIT_ID: ("reversed", Decimal(0))}

  async def test_writes_an_attested_invoice_back_as_approved(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await self.run(session, company, user, approved_at=ATTESTED_AT)).ok
    assert (await self.stored(session, company))[ORIGINAL_ID] == ("approved", Decimal(1000))

  async def test_previews_the_same_status_on_a_dry_run(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await self.run(session, company, user, dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview is not None and outcome.preview["restored_status"] == "registered"
    assert await self.stored(session, company) == {ORIGINAL_ID: ("credited", Decimal(0)), CREDIT_ID: ("credited", Decimal(0))}
