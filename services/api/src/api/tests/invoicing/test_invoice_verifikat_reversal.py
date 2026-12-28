"""Port of src/lib/invoices/__tests__/invoice-verifikat-reversal.test.ts (9 cases), on real rows. A storno of a customer
invoice's verifikat: refused before the storno once the invoice is sent or paid (Kreditera is the way), and once it is
credited or written off (its sale is out of the ledger already); a verifikat whose invoice is a draft or cancelled, or that
no invoice points at, passes."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.service import IssuedInvoiceStornoError, WithdrawnInvoiceStornoError
from api.common.error_messages import get_error_message
from api.invoices.invoice_verifikat_reversal import assert_invoice_verifikat_reversible
from api.tests.bookkeeping.reverse_entry_harness import insert_entry, replica
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.salary.conftest import rename_table
from sqlalchemy.ext.asyncio import AsyncSession


class Books:
  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.s, self.number = session, seeded, 0

  async def verifikat(self) -> str:
    self.number += 1
    return await insert_entry(self.session, self.s, "invoice_created", number=self.number)

  async def invoice(self, status: str, verifikat: str | None, *, company_id: UUID | None = None) -> str:
    invoice_id = str(uuid4())
    await replica(
      self.session,
      """
        INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, total, journal_entry_id)
        VALUES (:id, :u, :c, NULL, :n, :d, :d, :status, :total, :je)
      """,
      id=invoice_id,
      u=self.s.user_id,
      c=company_id or self.s.company_id,
      n=invoice_id,
      d=date(2026, 3, 1),
      status=status,
      total=Decimal(100),
      je=verifikat,
    )
    return invoice_id

  async def check(self, verifikat: str) -> None:
    await assert_invoice_verifikat_reversible(self.session, self.s.company_id, verifikat)


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return Books(session, await seed_company(session))


class TestAssertInvoiceVerifikatReversible:
  @pytest.mark.asyncio
  @pytest.mark.parametrize("status", ["sent", "overdue", "partially_paid", "paid"])
  async def test_refuses_the_verifikat_of_an_issued_invoice(self, books: Books, status: str) -> None:
    sale = await books.verifikat()
    invoice_id = await books.invoice(status, sale)
    with pytest.raises(IssuedInvoiceStornoError) as refusal:
      await books.check(sale)
    assert refusal.value.code == "INVOICE_STORNO_ISSUED"
    assert getattr(refusal.value, "invoiceId", None) == invoice_id

  @pytest.mark.asyncio
  @pytest.mark.parametrize("status", ["credited", "written_off"])
  async def test_refuses_the_verifikat_of_a_withdrawn_invoice_the_sale_is_out_of_the_ledger_already(self, books: Books, status: str) -> None:
    sale = await books.verifikat()
    invoice_id = await books.invoice(status, sale)
    with pytest.raises(WithdrawnInvoiceStornoError) as refusal:
      await books.check(sale)
    assert refusal.value.code == "INVOICE_STORNO_WITHDRAWN"
    assert (getattr(refusal.value, "invoiceId", None), getattr(refusal.value, "invoiceStatus", None)) == (invoice_id, status)

  @pytest.mark.asyncio
  @pytest.mark.parametrize("status", ["draft", "cancelled"])
  async def test_lets_the_verifikat_of_a_draft_or_cancelled_invoice_through(self, books: Books, status: str) -> None:
    """Postgres refuses a draft that names a verifikat (invoices_draft_has_no_verifikat), so the draft names none."""
    sale = await books.verifikat()
    await books.invoice(status, None if status == "draft" else sale)
    await books.check(sale)

  @pytest.mark.asyncio
  async def test_lets_a_verifikat_no_invoice_points_at_through(self, books: Books) -> None:
    """A Bokför orphan that lost its link race."""
    orphan = await books.verifikat()
    await books.invoice("sent", await books.verifikat())
    await books.check(orphan)

  @pytest.mark.asyncio
  async def test_reads_only_the_invoice_that_points_at_the_verifikat(self, books: Books) -> None:
    """A credited invoice refuses the storno of its own verifikat, never of another one."""
    await books.invoice("credited", await books.verifikat())
    other = await books.verifikat()
    await books.invoice("cancelled", other)
    await books.check(other)

  @pytest.mark.asyncio
  async def test_reads_company_scoped(self, books: Books) -> None:
    sale = await books.verifikat()
    await books.invoice("sent", sale, company_id=(await seed_company(books.session)).company_id)
    await books.check(sale)

  @pytest.mark.asyncio
  async def test_raises_on_a_failed_read_unknown_is_never_reversible(self, books: Books) -> None:
    await rename_table(books.session, "invoices")
    with pytest.raises(RuntimeError, match="lookup by voucher failed"):
      await books.check(str(uuid4()))

  def test_names_kreditera_in_the_swedish_refusal_and_credit_in_the_english_one(self) -> None:
    refusal = IssuedInvoiceStornoError("inv-1")
    assert "Kreditera fakturan i stället" in str(get_error_message(refusal))
    assert "Credit the invoice instead" in str(get_error_message(refusal, locale="en"))

  def test_names_what_undoes_a_credit_or_a_kundforlust_never_kreditera(self) -> None:
    refusal = WithdrawnInvoiceStornoError("inv-1", "credited")
    sv = str(get_error_message(refusal))
    assert "redan krediterad eller avskriven som kundförlust" in sv
    assert "Ångra kreditering på fakturan" in sv
    assert "kundförlustens verifikation återförs" in sv
    assert "Kreditera " not in sv
    en = str(get_error_message(refusal, locale="en"))
    assert "already credited or written off" in en
    assert "Undo credit" in en
    assert "reversing its customer loss voucher" in en
