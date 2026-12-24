"""Port of tests/pg/bulk-book-cash-account-ledger.pg.test.ts (15 cases): bulk_book_transactions measures the bank net on
the ledgers the rows settle on, as capture_bank_booking_context resolves them (20261010200000, crm#1136):

- a ledger outside 19xx (the Stripe balance on 1686) is measured on that ledger alone;
- a 19xx ledger keeps the rule it had: the whole 1900-1999 range must move by the rows' sum, and
  BANK_BOOKING_SETTLEMENT_CHANGED still refuses a line on another 19xx account than the row's own;
- a row with no cash account settles where it always did: the company's only enabled account in its currency, else 1930.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.tests.banking.pg_world import refusal, rows, scalar, subset
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_cash_account, insert_posted_journal_entry, insert_transaction, seed_company
from api.transactions.bulk_book import bulk_book_transactions_rpc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DATE = date(2026, 6, 5)

CHART = [
  ("1686", "Fordringar för kontokort och kuponger", 1, "asset", "debit"),
  ("1930", "Företagskonto", 1, "asset", "debit"),
  ("1940", "Övriga bankkonton", 1, "asset", "debit"),
  ("2611", "Utgående moms 25%", 2, "liability", "credit"),
  ("3001", "Försäljning 25% moms", 3, "revenue", "credit"),
  ("6570", "Bankkostnader", 6, "expense", "debit"),
]

type BookLine = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class Booked:
  result: dict[str, Any]
  lines: list[BookLine]
  context: list[dict[str, Any]]
  links: int

  @property
  def settled_on(self) -> list[str]:
    return sorted(c["settlement_account"] for c in self.context)


@dataclass(frozen=True, slots=True)
class Tenant:
  """A company with the accounts these tests book on, and no cash accounts yet."""

  session: AsyncSession
  seeded: Seeded

  async def cash_account(self, ledger_account: str) -> UUID:
    return await insert_cash_account(self.session, self.seeded.company_id, ledger_account)

  async def row(self, amount: str, cash_account_id: UUID | None) -> UUID:
    s = self.seeded
    return await insert_transaction(self.session, s.company_id, s.user_id, amount=Decimal(amount), transaction_date=DATE, cash_account_id=cash_account_id)

  async def voucher(self, *lines: Line) -> UUID:
    return await insert_posted_journal_entry(self.session, self.seeded, voucher_number=1, lines=lines, entry_date=DATE)

  async def link(self, tx: UUID, voucher: UUID) -> dict[str, Any]:
    async with as_user(self.session, self.seeded.user_id):
      return await bulk_book_transactions_rpc(self.session, [tx], voucher, None, self.seeded.company_id)

  async def book_new(self, txs: Sequence[UUID], *lines: BookLine) -> Booked:
    """The samlingsverifikat with these (account, debit, credit) lines, as the signed-in owner books it."""
    new_entry = {
      "description": "Samlingsverifikation",
      "lines": [{"account_number": n, "debit_amount": Decimal(d), "credit_amount": Decimal(c), "currency": "SEK"} for n, d, c in lines],
    }
    async with as_user(self.session, self.seeded.user_id):
      result = await bulk_book_transactions_rpc(self.session, txs, None, new_entry, self.seeded.company_id)
    if not result["ok"]:
      return Booked(result, [], [], 0)
    entry = {"e": result["journal_entry_id"]}
    posted = await rows(
      self.session, "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order", **entry
    )
    (header,) = await rows(self.session, "SELECT status, bank_booking_context FROM journal_entries WHERE id = :e", **entry)
    assert header["status"] == "posted"
    links = await scalar(self.session, "SELECT count(*) FROM transaction_voucher_links WHERE journal_entry_id = :e AND role = 'bank_line'", **entry)
    return Booked(
      result,
      [(line["account_number"], f"{line['debit_amount']:.2f}", f"{line['credit_amount']:.2f}") for line in posted],
      header["bank_booking_context"],
      links,
    )


async def seed_tenant(session: AsyncSession) -> Tenant:
  s = await seed_company(session)
  for number, name, cls, account_type, normal in CHART:
    await session.execute(
      text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
              VALUES (:u, :c, :n, :name, :cls, :t, :nb, true)"""),
      {"u": s.user_id, "c": s.company_id, "n": number, "name": name, "cls": cls, "t": account_type, "nb": normal},
    )
  return Tenant(session, s)


def mismatch(**details: int) -> dict[str, Any]:
  return {"ok": False, "code": "BULK_BOOK_AMOUNT_MISMATCH", "details": details}


class TestACashAccountOutside19xx:
  async def test_books_the_rows_of_a_1686_cash_account_into_one_samlingsverifikat(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    stripe = await tenant.cash_account("1686")
    await tenant.cash_account("1930")
    charges = [await tenant.row("100", stripe), await tenant.row("25", stripe)]

    booked = await tenant.book_new(charges, ("1686", "125", "0"), ("3001", "0", "100"), ("2611", "0", "25"))

    assert subset(booked.result, {"ok": True, "mode": "create_new", "linked_tx_count": 2, "tx_sum": 125}), booked.result
    assert booked.lines == [("1686", "125.00", "0.00"), ("3001", "0.00", "100.00"), ("2611", "0.00", "25.00")]
    assert (booked.settled_on, booked.links) == (["1686", "1686"], 2)

  async def test_books_a_fee_row_on_1686_money_out_credits_the_ledger(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    fee = await tenant.row("-3.75", await tenant.cash_account("1686"))

    booked = await tenant.book_new([fee], ("6570", "3.75", "0"), ("1686", "0", "3.75"))

    assert subset(booked.result, {"ok": True, "tx_sum": Decimal("-3.75")}), booked.result

  async def test_links_a_payout_row_on_1686_and_the_bank_row_it_arrives_as_to_the_one_verifikat_that_moved_the_money(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    payout_out = await tenant.row("-1000", await tenant.cash_account("1686"))
    payout_in = await tenant.row("1000", await tenant.cash_account("1930"))
    # Debit 1930 / credit 1686: for the 1686 row the 1930 debit is the other end of the transfer, not its bank side.
    voucher = await tenant.voucher(Line("1930", debit_amount=1000), Line("1686", credit_amount=1000))

    for tx, tx_sum in ((payout_out, -1000), (payout_in, 1000)):
      linked = await tenant.link(tx, voucher)
      assert subset(
        {**linked, "journal_entry_id": str(linked.get("journal_entry_id"))},
        {"ok": True, "mode": "link_existing", "journal_entry_id": str(voucher), "tx_sum": tx_sum},
      ), linked

    pointers = await rows(session, "SELECT journal_entry_id FROM transactions WHERE id = ANY(:ids)", ids=[payout_out, payout_in])
    assert [p["journal_entry_id"] for p in pointers] == [voucher, voucher]

  async def test_measures_a_1686_row_on_1686_alone_a_bank_line_on_1930_instead_is_a_mismatch(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    stripe = await tenant.cash_account("1686")
    await tenant.cash_account("1930")

    booked = await tenant.book_new([await tenant.row("125", stripe)], ("1930", "125", "0"), ("3001", "0", "125"))

    assert subset(booked.result, mismatch(tx_sum=125, lines_bank_net=0)), booked.result


class TestAGenuineMismatchStillAnswersAmountMismatch:
  async def test_for_the_lines_of_a_new_verifikat_on_1686(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    stripe = await tenant.cash_account("1686")
    charges = [await tenant.row("100", stripe), await tenant.row("25", stripe)]

    booked = await tenant.book_new(charges, ("1686", "500", "0"), ("3001", "0", "500"))

    assert subset(booked.result, mismatch(tx_sum=125, lines_bank_net=500)), booked.result

  async def test_for_an_existing_verifikat_whose_1686_net_is_not_the_row_sum(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    payout = await tenant.row("-1000", await tenant.cash_account("1686"))
    voucher = await tenant.voucher(Line("1930", debit_amount=400), Line("1686", credit_amount=400))

    result = await tenant.link(payout, voucher)

    assert subset(result, mismatch(tx_sum=-1000, voucher_bank_net=-400)), result
    assert await scalar(session, "SELECT count(*) FROM transaction_voucher_links WHERE transaction_id = :t", t=payout) == 0

  async def test_for_the_lines_of_a_new_verifikat_on_1930(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    bank = await tenant.cash_account("1930")
    deposits = [await tenant.row("100", bank), await tenant.row("200", bank)]

    booked = await tenant.book_new(deposits, ("1930", "500", "0"), ("3001", "0", "500"))

    assert subset(booked.result, mismatch(tx_sum=300, lines_bank_net=500)), booked.result


class TestRowsOn19xxLedgersKeepTheRuleTheyHad:
  async def test_books_the_rows_of_a_1930_cash_account(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    bank = await tenant.cash_account("1930")
    await tenant.cash_account("1686")
    deposits = [await tenant.row("100", bank), await tenant.row("25", bank)]

    booked = await tenant.book_new(deposits, ("1930", "125", "0"), ("3001", "0", "100"), ("2611", "0", "25"))

    assert subset(booked.result, {"ok": True, "mode": "create_new", "linked_tx_count": 2, "tx_sum": 125}), booked.result
    assert booked.settled_on == ["1930", "1930"]

  async def test_still_counts_the_whole_19xx_range_and_refuses_a_line_on_another_19xx_account_per_ledger(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    deposit = await tenant.row("125", await tenant.cash_account("1930"))

    # The 19xx sum is right (the first comparison passes, as before), the ledger is not the row's own.
    refused = await refusal(session, tenant.book_new([deposit], ("1940", "125", "0"), ("3001", "0", "125")))

    assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SETTLEMENT_CHANGED")

  async def test_still_answers_a_mismatch_for_a_transfer_whose_other_end_is_a_19xx_account_unchanged(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    transfer_out = await tenant.row("-100", await tenant.cash_account("1930"))

    booked = await tenant.book_new([transfer_out], ("1940", "100", "0"), ("1930", "0", "100"))

    assert subset(booked.result, mismatch(tx_sum=-100, lines_bank_net=0)), booked.result


class TestABatchAcrossA19xxLedgerAndAnother:
  async def seed_batch(self, session: AsyncSession) -> tuple[Tenant, list[UUID]]:
    tenant = await seed_tenant(session)
    return tenant, [await tenant.row("100", await tenant.cash_account("1930")), await tenant.row("25", await tenant.cash_account("1686"))]

  async def test_books_when_each_ledger_moves_by_its_own_rows(self, session: AsyncSession) -> None:
    tenant, batch = await self.seed_batch(session)

    booked = await tenant.book_new(batch, ("1930", "100", "0"), ("1686", "25", "0"), ("3001", "0", "125"))

    assert subset(booked.result, {"ok": True, "linked_tx_count": 2, "tx_sum": 125}), booked.result
    assert booked.settled_on == ["1686", "1930"]

  async def test_refuses_the_right_total_on_the_wrong_ledgers(self, session: AsyncSession) -> None:
    tenant, batch = await self.seed_batch(session)

    refused = await refusal(session, tenant.book_new(batch, ("1930", "25", "0"), ("1686", "100", "0"), ("3001", "0", "125")))

    assert (refused.code, refused.message) == ("PT409", "BANK_BOOKING_SETTLEMENT_CHANGED")


class TestARowWithNoCashAccount:
  async def test_settles_on_1930_when_the_company_has_several_accounts_in_its_currency_as_before(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    await tenant.cash_account("1930")
    await tenant.cash_account("1686")

    booked = await tenant.book_new([await tenant.row("125", None)], ("1930", "125", "0"), ("3001", "0", "125"))

    assert subset(booked.result, {"ok": True, "tx_sum": 125}), booked.result
    assert subset(booked.context, [{"cash_account_id": None, "settlement_account": "1930"}])

  async def test_settles_on_1930_when_the_company_has_no_cash_accounts_at_all_as_before(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)

    booked = await tenant.book_new([await tenant.row("-80", None)], ("6570", "80", "0"), ("1930", "0", "80"))

    assert subset(booked.result, {"ok": True, "tx_sum": -80}), booked.result
    assert subset(booked.context, [{"cash_account_id": None, "settlement_account": "1930"}])

  async def test_settles_on_the_only_enabled_account_also_when_that_account_is_1686(self, session: AsyncSession) -> None:
    tenant = await seed_tenant(session)
    await tenant.cash_account("1686")

    booked = await tenant.book_new([await tenant.row("125", None)], ("1686", "125", "0"), ("3001", "0", "100"), ("2611", "0", "25"))

    assert subset(booked.result, {"ok": True, "tx_sum": 125}), booked.result
    assert subset(booked.context, [{"cash_account_id": None, "settlement_account": "1686"}])
