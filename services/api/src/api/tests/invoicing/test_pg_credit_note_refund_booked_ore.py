"""Port of tests/pg/credit-note-refund-booked-ore.pg.test.ts: the refund of a kreditfaktura whose own verifikat booked the
öresavrundning. An original of 999,75 issued at the rounded "Att betala" (Dr 1510 1 000, Cr 3740 0,25), paid 1 000, and its
credit note mirroring that (Cr 1510 1 000, Dr 3740 0,25). The refund is planned from the credit note's verifikat as the
ledger holds it, through the calls the door makes, and posted. Afterwards 1510 and 3740 carry nothing for the pair and the
bank is back where it started: the customer paid 1 000 and got 1 000."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from api.invoices.credit_note_booked_ore import read_credit_note_booked_ore
from api.invoices.credit_note_refund_plan import CreditNoteRefundPlan, plan_credit_note_refund, refund_ledger_amount
from api.invoices.refund_credit_note import RefundLines, build_credit_note_refund_lines
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice, invoice_row
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def account_sum(session: AsyncSession, entry_ids: list[UUID], account: str) -> Decimal:
  return await scalar(
    session,
    "SELECT COALESCE(SUM(debit_amount - credit_amount), 0) FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids) AND account_number = :a",
    ids=entry_ids,
    a=account,
  )


async def test_pays_back_what_1510_carries_so_1510_3740_and_the_bank_net_to_zero(session: AsyncSession) -> None:
  s = await seed_company(session)
  issue = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=1,
    entry_date=date(2026, 1, 15),
    description="Faktura",
    lines=(Line("1510", debit_amount=1000), Line("3001", credit_amount="799.80"), Line("2611", credit_amount="199.95"), Line("3740", credit_amount="0.25")),
  )
  payment = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=2,
    entry_date=date(2026, 2, 1),
    description="Inbetalning",
    source_type="invoice_paid",
    lines=(Line("1930", debit_amount=1000), Line("1510", credit_amount=1000)),
  )
  credit = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=3,
    entry_date=date(2026, 3, 1),
    description="Kreditfaktura",
    lines=(Line("1510", credit_amount=1000), Line("3001", debit_amount="799.80"), Line("2611", debit_amount="199.95"), Line("3740", debit_amount="0.25")),
  )
  customer = await insert_customer(session, s.company_id, s.user_id, "Kund AB", customer_type="swedish_business")
  original_id = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="paid",
    invoice_number="F-1",
    customer_id=customer,
    invoice_date=date(2026, 1, 15),
    due_date=date(2026, 2, 14),
    subtotal=Decimal("799.80"),
    vat_amount=Decimal("199.95"),
    total=Decimal("999.75"),
    paid_amount=Decimal("999.75"),
    journal_entry_id=issue,
  )
  credit_note_id = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="sent",
    invoice_number="K-1",
    customer_id=customer,
    invoice_date=date(2026, 3, 1),
    due_date=date(2026, 3, 1),
    subtotal=Decimal("-799.80"),
    vat_amount=Decimal("-199.95"),
    total=Decimal("-999.75"),
    credited_invoice_id=original_id,
    journal_entry_id=credit,
  )
  credit_note, original = await invoice_row(session, credit_note_id), await invoice_row(session, original_id)

  booked_ore = await read_credit_note_booked_ore(session, s.company_id, credit_note)
  assert booked_ore == Decimal("0.25")

  plan = plan_credit_note_refund(credit_note, original)
  assert isinstance(plan, CreditNoteRefundPlan), plan
  assert (plan.owed, plan.settles_credit) == (Decimal("999.75"), True)
  # The figure the door used to refund leaves the öre on 1510.
  before = [issue, payment, credit]
  assert await account_sum(session, before, "1510") == -1000
  assert plan.owed + await account_sum(session, before, "1510") == Decimal("-0.25")

  built = build_credit_note_refund_lines(
    {"invoice_number": "K-1", "customer": {"name": "Kund AB"}, "default_dimensions": {}},
    refund_ledger_amount(plan.owed, plan.settles_credit, booked_ore),
    "1930",
  )
  assert isinstance(built, RefundLines), built
  refund = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=4,
    entry_date=date(2026, 3, 5),
    description=built.description,
    source_type="invoice_paid",
    lines=[Line(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in built.lines],
  )
  for account in ("1510", "3740", "1930"):
    assert await account_sum(session, [*before, refund], account) == 0, account


async def test_reads_no_ore_off_a_credit_note_booked_at_its_exact_total(session: AsyncSession) -> None:
  s = await seed_company(session)

  async def credit_entry(number: int, *lines: Line) -> UUID:
    return await insert_posted_journal_entry(session, s, voucher_number=number, entry_date=date(2026, 3, 1), description="Kreditfaktura", lines=lines)

  exact = await credit_entry(1, Line("1510", credit_amount="999.75"), Line("3001", debit_amount="799.80"), Line("2611", debit_amount="199.95"))
  credit_note = {"total": Decimal("-999.75"), "currency": "SEK", "journal_entry_id": exact}
  assert await read_credit_note_booked_ore(session, s.company_id, credit_note) == 0
  # Another company's id finds no verifikat, also of one that booked its öre: nothing is read across tenants.
  rounded = await credit_entry(
    2, Line("1510", credit_amount=1000), Line("3001", debit_amount="799.80"), Line("2611", debit_amount="199.95"), Line("3740", debit_amount="0.25")
  )
  other = await seed_company(session)
  for entry in (exact, rounded):
    assert await read_credit_note_booked_ore(session, other.company_id, {**credit_note, "journal_entry_id": entry}) == 0
