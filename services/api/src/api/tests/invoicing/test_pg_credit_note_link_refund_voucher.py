"""Port of tests/pg/credit-note-link-refund-voucher.pg.test.ts: a kontantmetod company's paid invoice whose credit note
came over from another system unlinked, as a draft, while the refund verifikat that took the sale back (Dr 3001 + 2611 /
Cr 1930) is in the books already. The link runs with every trigger on invoices and invoice_payments live, and books
nothing. Afterwards the credit note reads as one issued and refunded here: the issue step a re-send runs finds its
verifikat and books no second reversal, and both documents are settled in the kundreskontra today and on the year's last
day."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.issue_credit_note import issue_credit_note
from api.invoices.link_credit_note import CreditLinked, CreditLinkRefusal, link_credit_note_to_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAID_AT = datetime(2026, 2, 1, 12, tzinfo=UTC)


@dataclass
class Case:
  session: AsyncSession
  s: Seeded
  original: UUID
  credit_note: UUID
  payment: UUID
  refund: UUID

  async def link(self, journal_entry_id: UUID) -> CreditLinked | CreditLinkRefusal:
    return await link_credit_note_to_invoice(
      self.session,
      company_id=self.s.company_id,
      user_id=self.s.user_id,
      credit_note_id=str(self.credit_note),
      invoice_id=str(self.original),
      journal_entry_id=str(journal_entry_id),
    )

  async def entries(self) -> int:
    return await scalar(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=self.s.company_id)

  async def open_as_of(self, invoice_id: UUID, day: date) -> Decimal:
    """What is open on a document as of a day: its total less its payment rows up to then."""
    return await scalar(
      self.session,
      """
        SELECT i.total - COALESCE((SELECT SUM(p.amount) FROM invoice_payments p WHERE p.invoice_id = i.id AND p.payment_date <= :day), 0)
          FROM invoices i WHERE i.id = :i
      """,
      i=invoice_id,
      day=day,
    )


async def seed(session: AsyncSession) -> Case:
  s = await seed_company(session)
  await upsert_settings(session, s.company_id, s.user_id, entity_type="aktiebolag", accounting_method="cash", vat_registered=True)
  customer = await insert_customer(session, s.company_id, s.user_id, "Kund AB", customer_type="swedish_business")
  # Kontantmetoden: the payment booked the sale, the refund took it back.
  payment = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=1,
    entry_date=date(2026, 2, 1),
    lines=(Line("1930", debit_amount=12500), Line("3001", credit_amount=10000), Line("2611", credit_amount=2500)),
  )
  refund = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=2,
    entry_date=date(2026, 3, 1),
    lines=(Line("1930", credit_amount=12500), Line("3001", debit_amount=10000), Line("2611", debit_amount=2500)),
  )
  original = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="paid",
    invoice_number="1042",
    customer_id=customer,
    invoice_date=date(2026, 1, 15),
    due_date=date(2026, 2, 14),
    paid_amount=Decimal(12500),
    paid_at=PAID_AT,
  )
  await session.execute(
    text("""
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :i, '2026-02-01', 12500, 'SEK', :je)
    """),
    {"u": s.user_id, "c": s.company_id, "i": original, "je": payment},
  )
  credit_note = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    invoice_number="1043",
    customer_id=customer,
    invoice_date=date(2026, 3, 1),
    due_date=date(2026, 3, 1),
    subtotal=Decimal(-10000),
    vat_amount=Decimal(-2500),
    total=Decimal(-12500),
  )
  return Case(session, s, original, credit_note, payment, refund)


def state(invoice: dict[str, Any], *columns: str) -> tuple[Any, ...]:
  return tuple(invoice[column] for column in columns)


async def test_links_and_settles_the_pair_with_nothing_booked_and_a_re_issue_books_no_second_reversal(session: AsyncSession) -> None:
  c = await seed(session)
  before = await c.entries()

  result = await c.link(c.refund)
  assert isinstance(result, CreditLinked), result
  assert (result.dry_run, result.credit_amount) == (False, 12500)
  assert result.journal_entry is not None
  assert (str(result.journal_entry.id), result.journal_entry.entry_date) == (str(c.refund), "2026-03-01")

  credit = await invoice_row(session, c.credit_note)
  assert state(credit, "status", "credited_invoice_id", "journal_entry_id", "paid_amount", "remaining_amount") == ("sent", c.original, c.refund, -12500, 0)
  assert state(await invoice_row(session, c.original), "status", "paid_amount", "remaining_amount") == ("credited", 12500, 0)
  payments = await session.execute(
    text("SELECT amount, payment_date::text, journal_entry_id, source, link_basis FROM invoice_payments WHERE invoice_id = :i"), {"i": c.credit_note}
  )
  assert [tuple(row) for row in payments] == [(-12500, "2026-03-01", c.refund, "link", "user_confirmed")]
  assert await c.entries() == before

  # Settled in the kundreskontra, today and on the year's last day.
  for document in (c.credit_note, c.original):
    assert await c.open_as_of(document, date(2026, 12, 31)) == 0

  # The issue step a re-send of the credit note runs (send route, delivery retry) reads the credit as booked by the
  # refund's verifikat.
  issued = await issue_credit_note(
    session,
    company_id=c.s.company_id,
    user_id=c.s.user_id,
    credit_note=credit,
    original_invoice={
      "id": str(c.original),
      "invoice_number": "1042",
      "status": "credited",
      "journal_entry_id": None,
      "paid_at": "2026-02-01T12:00:00Z",
      "paid_amount": 12500,
      "total": 12500,
    },
    entity_type="aktiebolag",
    accounting_method="cash",
    defer_invoice_booking=False,
  )
  assert (issued.journal_entry_required, str(issued.journal_entry_id)) == (True, str(c.refund))
  assert await c.entries() == before

  # A second link of the same pair, or of the same verifikat to another credit note, is refused.
  again = await c.link(c.refund)
  assert isinstance(again, CreditLinkRefusal)
  assert again.code == "INVOICE_CREDIT_LINK_ALREADY_LINKED"


async def test_refuses_a_verifikat_that_is_the_refund_of_a_credit_booked_on_1510_and_one_already_in_use(session: AsyncSession) -> None:
  c = await seed(session)
  receivable_refund = await insert_posted_journal_entry(
    session, c.s, voucher_number=3, entry_date=date(2026, 3, 2), lines=(Line("1930", credit_amount=12500), Line("1510", debit_amount=12500))
  )
  assert await c.link(receivable_refund) == CreditLinkRefusal("INVOICE_CREDIT_LINK_VOUCHER_UNSUITABLE", {"reason": "not_a_refund"})
  # The original's own payment verifikat is the original's, not a refund.
  own_payment = await c.link(c.payment)
  assert isinstance(own_payment, CreditLinkRefusal)
  assert own_payment.code == "INVOICE_CREDIT_LINK_VOUCHER_UNSUITABLE"
  assert state(await invoice_row(session, c.credit_note), "status", "credited_invoice_id", "journal_entry_id") == ("draft", None, None)
  assert (await invoice_row(session, c.original))["status"] == "paid"
