"""Port of tests/pg/link-bank-row-voucher-booked-ore.pg.test.ts: a bank row linked to a verifikat already posted, settling
a SEK customer invoice whose own verifikat booked the öresavrundning: 1510 at the rounded "Att betala" and the öre on 3740.
The verifikat is the payment booked by hand: Dr 1930 / Cr 1510 of what 1510 carries, the whole kronor that came in.

A row and a verifikat that both clear exactly what 1510 carries settle the invoice in full, the rule of the other
settlement doors (booked_ore_rounding over carried_sek_of). Everything else plans against the reskontra's remainder.

The door is api.transactions.link_journal_entry.link_transaction_to_journal_entry, ported at the previous pin, which
neither has the booked-öre plan nor refuses a row larger than the remainder. Both arrive with its delta row
(banking.delta.19), so the eight cases that need them are behind_pin on that row until it closes; the one with two
invoices on the verifikat also needs link_invoice_to_voucher's p_amount (invoicing.delta.18). The part payment runs.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.tests.fixtures.bank_row_shapes import Books, books
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, insert_transaction, scalar
from api.tests.integrity.test_pg_mark_paid_lines_booked_ore import Row, exact, invoice_row, matches, rounded_down, rounded_up
from api.tests.port_manifest import behind_pin
from api.transactions.link_journal_entry import link_transaction_to_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

booked_ore = behind_pin("files", "src/lib/transactions/link-journal-entry.ts", "linkTransactionToJournalEntry's booked öre plan")
plan_refusal = behind_pin("files", "src/lib/transactions/link-journal-entry.ts", "linkTransactionToJournalEntry's MATCH_AMOUNT_EXCEEDS_REMAINING")
link_amount = behind_pin("db_objects", "function:link_invoice_to_voucher", "link_invoice_to_voucher's p_amount")

PAID_ON = date(2026, 3, 20)
D = Decimal


async def payment_and_row(session: AsyncSession, b: Books, lines: list[Row], row_amount: Decimal | int) -> tuple[UUID, UUID]:
  """The payment booked by hand, and the bank row of what came in."""
  payment_id = await insert_posted_journal_entry(
    session,
    b.seeded,
    voucher_number=0,
    entry_date=PAID_ON,
    description="Verifikat",
    lines=[Line(a, debit_amount=d, credit_amount=c) for a, d, c in lines],
  )
  tx_id = await insert_transaction(session, b.company_id, b.user_id, amount=row_amount, transaction_date=PAID_ON, cash_account_id=b.cash)
  return payment_id, tx_id


def clears(amount: Decimal | int) -> list[Row]:
  return [("1930", amount, 0), ("1510", 0, amount)]


async def link(session: AsyncSession, b: Books, tx_id: UUID, journal_entry_id: UUID, invoice_id: Any, *, dry_run: bool = False) -> dict[str, Any]:
  params = {"transactionId": str(tx_id), "journalEntryId": str(journal_entry_id), "invoiceId": str(invoice_id)}
  return await run_with_actor(CommitActor("user"), lambda: link_transaction_to_journal_entry(session, b.user_id, b.company_id, params, dry_run=dry_run))


async def payment_rows(session: AsyncSession, invoice_id: Any) -> list[Decimal]:
  """The reskontra rows; the TS read them in created_at order, which ties in one transaction."""
  found = await session.execute(text("SELECT amount FROM invoice_payments WHERE invoice_id = :i ORDER BY amount DESC"), {"i": UUID(str(invoice_id))})
  return list(found.scalars())


async def balance(session: AsyncSession, entry_ids: list[UUID], account: str) -> Decimal:
  """Debit less credit on `account` over the given verifikat."""
  total: Decimal = await scalar(
    session,
    """
    SELECT COALESCE(SUM(debit_amount - credit_amount), 0) FROM journal_entry_lines
     WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND account_number = :account
    """,
    ids=entry_ids,
    account=account,
  )
  return total


def settled(status: str, paid: Decimal | int, remaining: Decimal | int) -> dict[str, Any]:
  return {"ok": True, "result": {"invoiceStatus": status, "paidAmount": paid, "remainingAmount": remaining}}


EXCEEDS = {"ok": False, "code": "MATCH_AMOUNT_EXCEEDS_REMAINING"}


class TestABankRowLinkedToAPaymentVerifikatThatClearsWhat1510CarriesTheInvoiceVerifikatHavingBookedTheOre:
  @booked_ore
  async def test_rounded_up_the_1000_that_clears_1510_settles_999_75_in_full(self, session: AsyncSession) -> None:
    """The reskontra agrees with 1510."""
    b = await books(session)
    row, issue_id = await rounded_up(session, b)
    payment_id, tx_id = await payment_and_row(session, b, clears(1000), 1000)

    outcome = await link(session, b, tx_id, payment_id, row["id"])

    assert matches(outcome, settled("paid", D("999.75"), 0)), outcome
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("999.75"), "remaining": 0}
    # The reskontra row is what the invoice owed, never the cash.
    assert await payment_rows(session, row["id"]) == [D("999.75")]
    assert await balance(session, [issue_id, payment_id], "1510") == 0
    assert await balance(session, [issue_id, payment_id], "3740") == D("-0.25")

  @booked_ore
  async def test_rounded_down_the_1000_settles_1000_40_in_full_instead_of_leaving_0_40_open(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_down(session, b)
    payment_id, tx_id = await payment_and_row(session, b, clears(1000), 1000)

    outcome = await link(session, b, tx_id, payment_id, row["id"])

    assert matches(outcome, settled("paid", D("1000.4"), 0)), outcome
    assert await invoice_row(session, row["id"]) == {"status": "paid", "paid": D("1000.4"), "remaining": 0}
    assert await payment_rows(session, row["id"]) == [D("1000.4")]
    assert await balance(session, [issue_id, payment_id], "1510") == 0

  @booked_ore
  async def test_a_dry_run_answers_the_same_settlement_and_writes_nothing(self, session: AsyncSession) -> None:
    b = await books(session)
    row, _ = await rounded_up(session, b)
    payment_id, tx_id = await payment_and_row(session, b, clears(1000), 1000)

    outcome = await link(session, b, tx_id, payment_id, row["id"], dry_run=True)

    assert matches(outcome, {"dryRun": True, **settled("paid", D("999.75"), 0)}), outcome
    assert await invoice_row(session, row["id"]) == {"status": "sent", "paid": 0, "remaining": D("999.75")}
    assert await payment_rows(session, row["id"]) == []

  @booked_ore
  async def test_a_part_payment_then_the_final_payment_that_clears_the_rest_of_what_1510_carries_settles_it_in_full(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)
    first_id, first_tx = await payment_and_row(session, b, clears(500), 500)
    assert matches(await link(session, b, first_tx, first_id, row["id"]), settled("partially_paid", 500, D("499.75")))

    last_id, last_tx = await payment_and_row(session, b, clears(500), 500)
    outcome = await link(session, b, last_tx, last_id, row["id"])

    assert matches(outcome, settled("paid", D("999.75"), 0)), outcome
    assert await payment_rows(session, row["id"]) == [500, D("499.75")]
    assert await balance(session, [issue_id, first_id, last_id], "1510") == 0

  @booked_ore
  @link_amount
  async def test_a_row_that_clears_the_last_of_what_1510_carries_beside_another_invoice_on_the_same_verifikat(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)
    other, other_issue_id = await exact(session, b)
    # One verifikat pays both: 1 000 for this invoice, 999,75 for the other.
    payment_id, tx_id = await payment_and_row(session, b, [("1930", D("1999.75"), 0), ("1510", 0, 1000), ("1510", 0, D("999.75"))], 1000)
    p_amount: dict[str, Any] = {"amount": D("999.75")}
    linked = await link_invoice_to_voucher_rpc(session, other["id"], payment_id, b.user_id, b.company_id, None, **p_amount)
    assert linked["ok"] is True, linked

    outcome = await link(session, b, tx_id, payment_id, row["id"])

    assert matches(outcome, settled("paid", D("999.75"), 0)), outcome
    assert await balance(session, [issue_id, other_issue_id, payment_id], "1510") == 0


class TestWhatStillPlansAgainstTheRemainderAsBefore:
  @plan_refusal
  async def test_a_verifikat_that_clears_only_the_remainder_is_refused_it_would_leave_0_25_on_1510(self, session: AsyncSession) -> None:
    b = await books(session)
    row, issue_id = await rounded_up(session, b)
    payment_id, tx_id = await payment_and_row(session, b, [("1930", 1000, 0), ("1510", 0, D("999.75")), ("3740", 0, D("0.25"))], 1000)

    outcome = await link(session, b, tx_id, payment_id, row["id"])

    assert matches(outcome, EXCEEDS), outcome
    assert await invoice_row(session, row["id"]) == {"status": "sent", "paid": 0, "remaining": D("999.75")}
    assert await balance(session, [issue_id], "1510") == 1000

  async def test_a_part_payment_of_a_rounded_invoice_stays_a_part_payment(self, session: AsyncSession) -> None:
    b = await books(session)
    row, _ = await rounded_up(session, b)
    payment_id, tx_id = await payment_and_row(session, b, clears(500), 500)

    outcome = await link(session, b, tx_id, payment_id, row["id"])

    assert matches(outcome, settled("partially_paid", 500, D("499.75"))), outcome

  @plan_refusal
  async def test_an_invoice_whose_1510_carries_the_remainder_999_75_settles_it_1000_is_refused(self, session: AsyncSession) -> None:
    b = await books(session)
    row, _ = await exact(session, b)
    over_id, over_tx = await payment_and_row(session, b, clears(1000), 1000)
    assert matches(await link(session, b, over_tx, over_id, row["id"]), EXCEEDS)

    payment_id, tx_id = await payment_and_row(session, b, clears(D("999.75")), D("999.75"))
    assert matches(await link(session, b, tx_id, payment_id, row["id"]), settled("paid", D("999.75"), 0))

  @plan_refusal
  async def test_a_verifikat_whose_151x_credit_is_more_than_what_1510_carries_is_planned_on_the_row_as_before(self, session: AsyncSession) -> None:
    b = await books(session)
    row, _ = await rounded_up(session, b)
    # 1 500 off 151x on one verifikat, no other invoice linked to it; the row is 1 000.
    payment_id, tx_id = await payment_and_row(session, b, [("1930", 1500, 0), ("1510", 0, 1000), ("1510", 0, 500)], 1000)

    assert matches(await link(session, b, tx_id, payment_id, row["id"]), EXCEEDS)
