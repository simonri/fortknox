"""src/lib/reconciliation/__tests__/bank-history.test.ts: the bank's history (crm#1221). Verifikat dated before the first
day the bank side covers leave the comparison, which starts there.

The TS answered get_bank_reconciliation_facts with a canned object; here the shape is rows: an imported year on 1930 (IB
10 000 on 2026-01-01, then +5 000 on 03-10 and -2 000 on 05-20 from before the bank connection), then the bank feed from
2026-07-20 with every row linked to its verifikat (+1 000 on 07-20, -300 on 08-05). The bank last reported 13 700 on
2026-10-15. The status cases are behind_pin until reconciliation.delta.04 brings getReconciliationStatus to the pin."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.reconciliation.bank_reconciliation import BankHistorySplit, get_reconciliation_status, split_before_bank_history
from api.tests.fixtures.pg import Seeded
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.rows import bank_lines, cash_account, entry, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

AT_PIN = behind_pin("files", "src/lib/reconciliation/bank-reconciliation.ts", "getReconciliationStatus' bank history split")


class Books:
  """The imported company, its cash account and the reads the cases vary."""

  def __init__(self, session: AsyncSession, s: Seeded, cash: UUID) -> None:
    self.session, self.s, self.cash = session, s, cash
    self.number = 0

  async def voucher(self, amount: int, on: date, *, source_type: str = "manual", other: str | None = None) -> UUID:
    self.number += 1
    return await entry(self.session, self.s, self.number, bank_lines(amount, other=other), on=on, source_type=source_type)

  async def bank_row(self, amount: int, on: date, je: UUID | None = None, *, is_ignored: bool = False) -> UUID:
    return await transaction(self.session, self.s, amount, on, journal_entry_id=je, cash_account_id=self.cash, is_ignored=is_ignored)

  async def reported(self, balance: int | None, at: datetime | None) -> None:
    await self.session.execute(
      text("UPDATE cash_accounts SET balance = :b, balance_updated_at = :at WHERE id = :id"), {"b": balance, "at": at, "id": self.cash}
    )

  async def status(self, date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
    return await get_reconciliation_status(self.session, self.s.company_id, date_from, date_to, "1930", "SEK", str(self.cash), True)


REPORTED_AT = datetime(2026, 10, 15, 5, tzinfo=UTC)


@pytest_asyncio.fixture
async def books(session: AsyncSession, tenant: Seeded) -> Books:
  b = Books(session, tenant, await cash_account(session, tenant.company_id, "1930", is_primary=True))
  await b.voucher(10000, date(2026, 1, 1), source_type="opening_balance", other="2081")
  await b.voucher(5000, date(2026, 3, 10), source_type="import")
  await b.voucher(-2000, date(2026, 5, 20), source_type="import")
  for amount, on in ((1000, date(2026, 7, 20)), (-300, date(2026, 8, 5))):
    await b.bank_row(amount, on, await b.voucher(amount, on))
  await b.reported(13700, REPORTED_AT)
  return b


@AT_PIN
@pytest.mark.asyncio
class TestGetReconciliationStatusTheBankHistory:
  async def test_moves_the_verifikat_before_the_first_bank_row_out_of_the_comparison(self, books: Books) -> None:
    s = await books.status()

    assert s["history_start"] == "2026-07-20"
    assert s["before_history_count"] == 2
    assert s["before_history_total"] == 3000
    # Movement from the history start: 1000 - 300, not 5000 - 2000 + 1000 - 300.
    assert s["gl_1930_period_movement"] == 700
    assert s["bank_transaction_total"] == 700
    assert s["difference"] == 0
    assert s["unmatched_gl_line_count"] == 0
    assert s["unmatched_gl_line_total"] == 0
    assert s["unexplained_difference"] == 0
    assert s["is_reconciled"] is True
    # The balance itself never moves: it is the balansräkning figure.
    assert s["gl_1930_balance"] == 13700

  async def test_leaves_the_unexplained_difference_exactly_where_the_whole_window_comparison_has_it(self, books: Books) -> None:
    split = await books.status()
    # The TS answered history_start null beside two bank rows, which rows cannot: an ignored row on the window's first
    # day starts the history there, so the whole window is compared, as before the split.
    await books.bank_row(1, date(2026, 1, 1), is_ignored=True)
    whole = await books.status()

    assert whole["history_start"] == "2026-01-01"
    assert whole["before_history_count"] == 0
    assert whole["difference"] == -3000
    assert whole["unmatched_gl_line_count"] == 2
    assert whole["is_reconciled"] is False
    assert whole["opening_difference"] is None
    assert split["unexplained_difference"] == whole["unexplained_difference"]

  async def test_has_no_history_start_without_a_bank_row(self, session: AsyncSession, tenant: Seeded) -> None:
    # The null history_start itself, on an account the bank has sent nothing for.
    b = Books(session, tenant, await cash_account(session, tenant.company_id, "1930", is_primary=True))
    await b.voucher(5000, date(2026, 3, 10), source_type="import")
    s = await b.status()

    assert s["history_start"] is None
    assert s["before_history_count"] == 0
    assert s["difference"] == -5000
    assert s["unmatched_gl_line_count"] == 1
    assert s["opening_difference"] is None

  async def test_compares_the_ledger_before_the_history_with_the_bank_saldo_that_day_once(self, books: Books) -> None:
    agrees = await books.status()
    # IB 10 000 + the two verifikat before the history (3 000).
    assert agrees["ledger_balance_before_start"] == 13000
    # The reported 13 700 less the 700 the bank moved since its first row.
    assert agrees["saldo_at_start"] == 13000
    assert agrees["opening_difference"] == 0

    await books.reported(14700, REPORTED_AT)
    differs = await books.status()
    assert differs["opening_difference"] == 1000
    # Informational: the comparison from the history start still reconciles.
    assert differs["is_reconciled"] is True
    assert differs["difference"] == 0

    await books.reported(None, None)
    unknown = await books.status()
    assert unknown["saldo_at_start"] is None
    assert unknown["opening_difference"] is None
    assert unknown["ledger_balance_before_start"] == 13000

    # A balance dated before the bank's first row says nothing about it.
    await books.reported(13700, datetime(2026, 7, 1, 5, tzinfo=UTC))
    assert (await books.status())["saldo_at_start"] is None

  async def test_takes_the_bank_saldo_through_the_balance_day_past_the_window_end(self, books: Books) -> None:
    # Window to 2026-09-30; the bank reported 13 750 on 2026-10-15, after a +50 row on 2026-10-02.
    await books.bank_row(50, date(2026, 10, 2))
    await books.reported(13750, REPORTED_AT)
    s = await books.status(None, "2026-09-30")

    assert s["before_history_count"] == 2
    assert s["difference"] == 0
    assert s["saldo_at_start"] == 13000
    assert s["opening_difference"] == 0

  async def test_keeps_a_verifikat_before_the_history_start_that_a_bank_row_is_linked_to_in_the_comparison(self, books: Books) -> None:
    # Booked the day before the first bank row (+400), which is linked to it: no ledger-only line, and the movement
    # carries it.
    await books.bank_row(400, date(2026, 7, 20), await books.voucher(400, date(2026, 7, 19)))
    await books.reported(14100, REPORTED_AT)
    s = await books.status()

    assert s["before_history_count"] == 2
    assert s["gl_1930_period_movement"] == 1100
    assert s["bank_transaction_total"] == 1100
    assert s["difference"] == 0
    assert s["ledger_balance_before_start"] == 13000
    assert s["opening_difference"] == 0

  async def test_an_older_bank_file_moves_the_history_start_back_and_the_verifikat_become_matchable_again(self, books: Books) -> None:
    await books.bank_row(5000, date(2026, 3, 10))
    s = await books.status()

    assert s["history_start"] == "2026-03-10"
    assert s["before_history_count"] == 0
    # Both verifikat are back on the list: the March one has its bank row now.
    assert s["unmatched_gl_line_count"] == 2
    assert s["unmatched_transaction_count"] == 1

  async def test_splits_nothing_when_the_window_starts_inside_the_history(self, books: Books) -> None:
    s = await books.status("2026-08-01", "2026-08-31")

    assert s["history_start"] == "2026-07-20"
    assert s["before_history_count"] == 0
    assert s["before_history_total"] == 0
    assert s["opening_difference"] is None
    assert s["difference"] == 0

  async def test_splits_nothing_when_the_window_ends_before_the_history(self, books: Books) -> None:
    # The verifikat stay missing on the bank.
    s = await books.status("2026-01-01", "2026-06-30")

    assert s["history_start"] == "2026-07-20"
    assert s["before_history_count"] == 0
    assert s["unmatched_gl_line_count"] == 2
    assert s["difference"] == -3000
    assert s["is_reconciled"] is False


BASE: dict[str, Any] = {
  "history_start": "2026-07-01",
  "window_from": "2026-01-01",
  "window_to": "2026-12-31",
  "lines": [
    {"journal_entry_id": "a", "entry_date": "2026-03-01"},
    {"journal_entry_id": "b", "entry_date": "2026-04-01"},
    {"journal_entry_id": "b", "entry_date": "2026-04-01"},
    {"journal_entry_id": "c", "entry_date": "2026-08-01"},
    {"journal_entry_id": "settled", "entry_date": "2026-02-01"},
  ],
  "open_by_entry": {"a": Decimal(100), "b": Decimal(-40), "c": Decimal(7), "settled": Decimal(55)},
  "settled_entry_ids": {"settled"},
  "entry_amount": lambda _: None,
}


class TestSplitBeforeBankHistory:
  def test_takes_the_open_unsettled_verifikat_dated_before_the_history_start_once_each(self) -> None:
    assert split_before_bank_history(**BASE) == BankHistorySplit("2026-07-01", frozenset({"a", "b"}), Decimal(60))

  def test_splits_nothing_without_a_history_or_when_the_history_start_is_outside_the_window(self) -> None:
    for history_start in (None, "2026-01-01", "2025-12-31", "2027-01-01"):
      assert split_before_bank_history(**{**BASE, "history_start": history_start}) == BankHistorySplit(None, frozenset(), Decimal(0))
    # No lower bound: any history start splits.
    assert split_before_bank_history(**{**BASE, "window_from": None}).split_at == "2026-07-01"

  def test_takes_a_verifikats_amount_from_its_counted_lines_when_the_candidate_carries_none_in_the_currency(self) -> None:
    foreign = {**BASE, "open_by_entry": {"a": None, "b": None}}
    assert split_before_bank_history(**{**foreign, "entry_amount": lambda entry_id: Decimal(9 if entry_id == "a" else 1)}).total == 10
    # An amount nothing can express keeps the whole window in the comparison.
    assert split_before_bank_history(**foreign).split_at is None
