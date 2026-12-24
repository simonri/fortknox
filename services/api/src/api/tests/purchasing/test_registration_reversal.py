"""Port of src/lib/supplier-invoices/__tests__/registration-reversal.test.ts (12): the supplier invoice side of a storno of
its registration verifikat. The invoices and payments are rows; a failed read is a table that is not there.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.service import SupplierInvoiceRegistrationCreditedError, SupplierInvoiceRegistrationHasPaymentsError
from api.common.error_messages import get_error_message
from api.models.user import User
from api.supplier_invoices.registration_reversal import (
  assert_supplier_invoice_registration_reversible,
  release_supplier_invoice_registration_after_reversal,
)
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.si_fakes import insert_si, put
from api.tests.tenancy.conftest import make_company
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, entry: str) -> None:
    self.session, self.company, self.user, self.entry = session, company, user, entry

  async def invoice(self, **columns: Any) -> str:
    """An approved, unpaid invoice whose registration is `entry`."""
    values = {"status": "approved", "registration_journal_entry_id": self.entry, **columns}
    return await insert_si(self.session, self.company, self.user.id, **values)

  async def payment(self, invoice_id: str) -> None:
    values = {"user_id": self.user.id, "company_id": self.company, "supplier_invoice_id": invoice_id, "payment_date": "2026-03-10", "amount": 100}
    await put(self.session, "supplier_invoice_payments", values)

  async def check(self) -> None:
    await assert_supplier_invoice_registration_reversible(self.session, self.company, self.entry)

  async def pointer(self, invoice_id: str) -> str | None:
    row = await fetch_row(self.session, "supplier_invoices", invoice_id)
    assert row is not None
    return None if row["registration_journal_entry_id"] is None else str(row["registration_journal_entry_id"])


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user, str(await posted_entry(session, company, user)))


@pytest_asyncio.fixture
async def payment_reads(session: AsyncSession) -> Any:
  """The statements that read supplier_invoice_payments."""
  seen: list[str] = []

  def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
    if "FROM supplier_invoice_payments" in statement:
      seen.append(statement)

  connection = (await session.connection()).sync_connection
  event.listen(connection, "before_cursor_execute", record)
  yield seen
  event.remove(connection, "before_cursor_execute", record)


class TestAssertSupplierInvoiceRegistrationReversible:
  async def test_lets_the_registration_of_an_unpaid_invoice_through(self, world: World) -> None:
    await world.invoice()
    await world.check()

  async def test_refuses_while_the_invoice_is_credited_before_any_payment_is_read(self, world: World, payment_reads: list[str]) -> None:
    invoice = await world.invoice(status="credited", is_credit_note=False)
    await world.payment(invoice)
    payment_reads.clear()
    with pytest.raises(SupplierInvoiceRegistrationCreditedError) as refusal:
      await world.check()
    assert (refusal.value.code, refusal.value.supplierInvoiceId) == ("SI_REGISTRATION_STORNO_CREDITED", invoice)
    assert payment_reads == []

  async def test_does_not_take_a_credit_note_row_resting_at_credited_for_a_credited_invoice(self, world: World) -> None:
    await world.invoice(status="credited", is_credit_note=True)
    await world.check()

  async def test_refuses_while_the_invoice_has_a_payment_row(self, world: World) -> None:
    invoice = await world.invoice()
    await world.payment(invoice)
    with pytest.raises(SupplierInvoiceRegistrationHasPaymentsError) as refusal:
      await world.check()
    assert (refusal.value.code, refusal.value.supplierInvoiceId) == ("SI_REGISTRATION_STORNO_HAS_PAYMENTS", invoice)

  async def test_refuses_while_the_invoice_carries_a_paid_amount_even_without_a_payment_row(self, world: World, payment_reads: list[str]) -> None:
    await world.invoice(status="paid", paid_amount=Decimal("1250.00"))
    payment_reads.clear()
    with pytest.raises(SupplierInvoiceRegistrationHasPaymentsError):
      await world.check()
    assert payment_reads == []

  async def test_lets_a_registration_no_invoice_points_at_through(self, world: World, payment_reads: list[str]) -> None:
    # The create flow undoing a failed registration: the invoice's pointer was never set to this verifikat.
    await world.payment(await world.invoice(registration_journal_entry_id=None))
    payment_reads.clear()
    await world.check()
    assert payment_reads == []

  async def test_reads_company_scoped_by_the_registration_pointer(self, world: World, session: AsyncSession, user: User) -> None:
    await world.payment(await world.invoice(registration_journal_entry_id=str(await posted_entry(session, world.company, user))))
    await world.invoice()
    await world.check()
    other = await make_company(session, user)
    await world.payment(await world.invoice())
    await assert_supplier_invoice_registration_reversible(session, other, world.entry)
    with pytest.raises(SupplierInvoiceRegistrationHasPaymentsError):
      await world.check()

  @pytest.mark.parametrize(("table", "message"), [("supplier_invoices", "lookup by voucher failed"), ("supplier_invoice_payments", "payment lookup failed")])
  async def test_raises_on_a_failed_read_unknown_is_never_reversible(self, world: World, session: AsyncSession, table: str, message: str) -> None:
    await world.invoice()
    await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_gone"))
    with pytest.raises(RuntimeError, match=message):
      await world.check()

  async def test_names_the_payments_to_undo_first_in_swedish_and_in_english(self) -> None:
    refusal = SupplierInvoiceRegistrationHasPaymentsError("si-1")
    assert "Ångra betalningarna först" in get_error_message(refusal)
    assert "Undo the payments first" in get_error_message(refusal, locale="en")

  async def test_names_undoing_the_credit_first_in_swedish_and_in_english(self) -> None:
    refusal = SupplierInvoiceRegistrationCreditedError("si-1")
    assert "Ångra krediteringen på fakturan först (Ångra kreditering)" in get_error_message(refusal)
    assert "Undo the credit on the invoice first" in get_error_message(refusal, locale="en")


class TestReleaseSupplierInvoiceRegistrationAfterReversal:
  async def test_clears_the_pointer_that_names_the_reversed_verifikat_and_nothing_else(self, world: World, session: AsyncSession, user: User) -> None:
    # An invoice booked again meanwhile keeps its new registration.
    booked_again = str(await posted_entry(session, world.company, user))
    reversed_, kept = await world.invoice(), await world.invoice(registration_journal_entry_id=booked_again)
    before = await fetch_row(session, "supplier_invoices", reversed_)
    await release_supplier_invoice_registration_after_reversal(session, uuid4(), world.entry)
    assert await world.pointer(reversed_) == world.entry
    await release_supplier_invoice_registration_after_reversal(session, world.company, world.entry)
    after = await fetch_row(session, "supplier_invoices", reversed_)
    assert before is not None and after is not None
    assert {k for k in after if after[k] != before[k]} <= {"registration_journal_entry_id", "updated_at"}
    assert (after["registration_journal_entry_id"], await world.pointer(kept)) == (None, booked_again)

  async def test_logs_a_failed_release_never_raises_the_storno_stands(self, world: World, session: AsyncSession) -> None:
    invoice = await world.invoice()
    await refuse_writes(session, "supplier_invoices")
    with structlog.testing.capture_logs() as logs:
      await release_supplier_invoice_registration_after_reversal(session, world.company, world.entry)
    assert [(entry["log_level"], entry["error"]) for entry in logs] == [("error", "refused")]
    assert await world.pointer(invoice) == world.entry
