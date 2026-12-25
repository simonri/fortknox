"""Port of src/lib/receipt-hunt/__tests__/underlag-elsewhere.test.ts (7) over api.expenses.receipt_hunt.underlag_elsewhere.

The invoice a payment verifikat settles, when its underlag already sits on the invoice's verifikat. Built from crm#1584:
migrated Bokio payments name their invoice verifikat only in the text ("... (V299)"), the invoice was booked in the previous
year, and a voucher number recurs every year. The rows are real, so a wrong filter shows up as a wrong answer.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.expenses.receipt_hunt.underlag_elsewhere import resolve_underlag_elsewhere
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import insert_document, replica
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Line = tuple[str, int, int]  # account, debit, credit


class Books:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.candidates: list[dict[str, Any]] = []
    self.lines: dict[str, list[dict[str, Any]]] = {}

  async def entry(self, series: str, number: int, on: str, lines: list[Line], *, document: bool = True, company: UUID | None = None) -> tuple[str, str]:
    """A posted verifikat, imported under its own number, with a document unless told otherwise."""
    owner = company or self.company
    entry_id = await insert_row(
      self.session,
      "journal_entries",
      user_id=self.user.id,
      company_id=owner,
      fiscal_period_id=uuid4(),
      entry_date=date.fromisoformat(on),
      description="Verifikat",
      source_type="import",
      status="posted",
      voucher_series=series,
      voucher_number=number,
      source_voucher_series=series,
      source_voucher_number=number,
    )
    for account, debit, credit in lines:
      await insert_row(self.session, "journal_entry_lines", journal_entry_id=entry_id, account_number=account, debit_amount=debit, credit_amount=credit)
    if not document:
      return str(entry_id), ""
    async with replica(self.session):
      return str(entry_id), str(await insert_document(self.session, owner, self.user.id, journal_entry_id=entry_id))

  def payment(self, on: str, description: str, lines: list[Line]) -> str:
    """A candidate with its own lines, the way the worklist hands them over."""
    entry_id = str(uuid4())
    self.candidates.append({"journal_entry_id": entry_id, "entry_date": on, "description": description})
    self.lines[entry_id] = [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]
    return entry_id

  async def resolve(self) -> dict[str, Any]:
    return dict(await resolve_underlag_elsewhere(self.session, self.company, self.candidates, self.lines))


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


class TestResolveUnderlagElsewhere:
  async def test_finds_the_invoice_a_migrated_payment_names_booked_the_year_before(self, books: Books) -> None:
    invoice, document = await books.entry("V", 299, "2025-12-28", [("2440", 0, 45475), ("2641", 9095, 0), ("6550", 36380, 0)])
    payment = books.payment("2026-01-26", "Leverantörsfaktura #1001 betald till Konsultbolaget AB (V299)", [("2440", 45475, 0), ("1932", 0, 45475)])
    assert await books.resolve() == {payment: {"voucher": "V299", "journal_entry_id": invoice, "entry_date": "2025-12-28", "document_id": document}}

  async def test_takes_the_latest_verifikat_with_that_number_dated_before_the_payment(self, books: Books) -> None:
    await books.entry("V", 229, "2025-10-29", [("2440", 0, 18750)])
    _, newest = await books.entry("V", 229, "2026-06-22", [("2440", 0, 5898)])
    # A third V229 dated after the payment cannot be the invoice it paid.
    await books.entry("V", 229, "2027-06-01", [("2440", 0, 100)])
    payment = books.payment("2026-09-07", "Leverantörsfaktura #2002 betald till Mässbolaget AB (V229)", [("2440", 5898, 0), ("1932", 0, 5898)])
    assert (await books.resolve())[payment]["document_id"] == newest

  async def test_ignores_a_reference_that_lands_on_a_verifikat_registering_no_invoice(self, books: Books) -> None:
    # A card purchase: no kundfordran, so not the customer invoice paid here.
    await books.entry("V", 103, "2026-02-01", [("6540", 200, 0), ("1932", 0, 200)])
    books.payment("2026-03-01", "Faktura #3003 betalad av Kund AB (V103)", [("1930", 1000, 0), ("1510", 0, 1000)])
    assert await books.resolve() == {}

  async def test_finds_a_customer_invoice_paid_in_and_leaves_a_purchase_with_a_reference_alone(self, books: Books) -> None:
    _, document = await books.entry("V", 60, "2024-09-14", [("1510", 40200, 0), ("3001", 0, 40200)])
    await books.entry("V", 4, "2024-01-01", [("2440", 0, 100)])
    paid_in = books.payment("2024-10-14", "Faktura #1012 betalad av Kunden ApS (V60)", [("1930", 40200, 0), ("1510", 0, 40200)])
    # A purchase whose text happens to end in a voucher reference is not a settlement.
    books.payment("2024-02-01", "Kortköp (V4)", [("6540", 100, 0), ("1932", 0, 100)])
    result = await books.resolve()
    assert list(result) == [paid_in]
    assert result[paid_in]["document_id"] == document

  @pytest.mark.parametrize("part_payment", [False, True], ids=["payment_journal_entry_id", "supplier_invoice_payments"])
  async def test_follows_the_apps_own_payment_link_to_the_registration_verifikat_holding_the_invoice(self, books: Books, part_payment: bool) -> None:
    registration, document = await books.entry("A", 12, "2026-04-01", [("2440", 0, 500), ("6540", 500, 0)])
    payment = books.payment("2026-04-30", "Betalning", [("2440", 500, 0), ("1930", 0, 500)])
    async with replica(books.session):
      invoice = await insert_supplier_invoice(
        books.session,
        books.company,
        books.user.id,
        registration_journal_entry_id=UUID(registration),
        payment_journal_entry_id=None if part_payment else UUID(payment),
      )
    if part_payment:
      await insert_row(
        books.session,
        "supplier_invoice_payments",
        user_id=books.user.id,
        company_id=books.company,
        supplier_invoice_id=invoice,
        journal_entry_id=UUID(payment),
        payment_date=date(2026, 4, 30),
        amount=500,
      )
    assert await books.resolve() == {payment: {"voucher": "A12", "journal_entry_id": registration, "entry_date": "2026-04-01", "document_id": document}}

  async def test_says_nothing_when_the_invoice_verifikat_has_no_document_either(self, books: Books) -> None:
    await books.entry("V", 8, "2026-01-02", [("2440", 0, 300)], document=False)
    books.payment("2026-02-01", "Leverantörsfaktura betald till Teleoperatören (V8)", [("2440", 300, 0), ("1932", 0, 300)])
    assert await books.resolve() == {}

  async def test_reads_only_the_company_it_was_asked_about(self, session: AsyncSession, user: User, books: Books) -> None:
    foreign = await make_company(session, user)
    await books.entry("V", 8, "2026-01-02", [("2440", 0, 300)], company=foreign)
    books.payment("2026-02-01", "Leverantörsfaktura betald till Teleoperatören (V8)", [("2440", 300, 0), ("1932", 0, 300)])
    assert await books.resolve() == {}
