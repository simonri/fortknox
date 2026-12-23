"""Port of src/lib/bookkeeping/__tests__/ledger-coverage.test.ts. The reads over real verifikat are in
test_feed_row_coverage.py."""

from collections.abc import Callable
from typing import Any

import pytest
from api.bookkeeping import entry_lines, migration_coverage_end
from api.bookkeeping.ledger_coverage import LedgerCoverage, ledger_coverage, ledger_covered_through
from api.tests.bookkeeping.settlement_ledger_fake import FakeVoucher, fake_ledger

pytestmark = pytest.mark.asyncio

SESSION: Any = object()


class Books:
  """The migrated ledger's end and the hand-entered vouchers, as the two reads answer them."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.migrated: str | None = None
    self.answer: Any = []
    self.calls: list[dict[str, Any]] = []

    async def fetch_migration_coverage_end(*_args: Any) -> str | None:
      return self.migrated

    async def fetch_entry_lines(session: Any, **options: Any) -> list[dict[str, Any]]:
      self.calls.append(options)
      if isinstance(self.answer, Exception):
        raise self.answer
      return await self.answer(session, **options) if callable(self.answer) else self.answer

    monkeypatch.setattr(migration_coverage_end, "fetch_migration_coverage_end", fetch_migration_coverage_end)
    monkeypatch.setattr(entry_lines, "fetch_entry_lines", fetch_entry_lines)

  def hand_vouchers(self, *days: str) -> None:
    """Hand-entered vouchers A1, A2, ... on 1686, one per day given."""
    self.answer = [
      {"account_number": "1686", "journal_entry": {"id": f"je-{i}", "entry_date": day, "voucher_series": "A", "voucher_number": i}}
      for i, day in enumerate(days, 1)
    ]

  async def through(self, from_day: str, accounts: tuple[str, ...] = ("1686",)) -> str | None:
    return await ledger_covered_through(SESSION, "company-1", accounts, from_day)

  async def coverage(self, from_day: str) -> LedgerCoverage | None:
    return await ledger_coverage(SESSION, "company-1", ["1686"], from_day)


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Books:
  return Books(monkeypatch)


def recorded(query_filter: Callable[[Any], Any]) -> list[tuple[str, tuple[Any, ...]]]:
  """The calls a filter callback makes on its builder, in order."""
  calls: list[tuple[str, tuple[Any, ...]]] = []

  class Builder:
    def __getattr__(self, name: str) -> Callable[..., "Builder"]:
      def call(*args: Any) -> "Builder":
        calls.append((name, args))
        return self

      return call

  query_filter(Builder())
  return calls


class TestLedgerCoveredThrough:
  async def test_is_none_when_nothing_from_the_day_on_is_booked_outside_the_feed(self, books: Books) -> None:
    assert await books.through("2026-10-01") is None

  async def test_reaches_the_last_hand_entered_voucher_on_the_settlement_account(self, books: Books) -> None:
    # A samlingsverifikat for 1-17 October, dated the 17th (crm#1386).
    books.hand_vouchers("2026-10-09", "2026-10-17")
    assert await books.through("2026-10-17") == "2026-10-17"

    [options] = books.calls
    assert recorded(options["filter_entries"]) == [
      ("eq", ("company_id", "company-1")),
      ("eq", ("status", "posted")),
      ("eq", ("source_type", "manual")),
      ("eq", ("bank_booking_context", "[]")),
      ("gte", ("entry_date", "2026-10-17")),
    ]
    assert recorded(options["filter_lines"]) == [("in_", ("account_number", ["1686"]))]

  async def test_reaches_the_end_of_the_migrated_ledger_on_any_account(self, books: Books) -> None:
    books.migrated = "2026-09-28"
    assert await books.through("2024-01-01") == "2026-09-28"

  async def test_ignores_a_migration_that_ended_before_the_chosen_day(self, books: Books) -> None:
    books.migrated = "2026-09-04"
    assert await books.through("2026-10-17") is None

  async def test_takes_the_later_of_the_two(self, books: Books) -> None:
    books.migrated = "2026-09-04"
    books.hand_vouchers("2026-09-30")
    assert await books.through("2026-09-01") == "2026-09-30"

  async def test_reads_no_hand_vouchers_for_a_connector_without_a_settlement_account(self, books: Books) -> None:
    assert await books.through("2026-10-01", ()) is None
    assert books.calls == []

  async def test_raises_when_the_vouchers_cannot_be_read_the_floor_is_never_guessed(self, books: Books) -> None:
    books.answer = RuntimeError("statement timeout")
    with pytest.raises(RuntimeError, match="statement timeout"):
      await books.through("2026-10-01")


class TestLedgerCoverage:
  """crm#1901: a refusal that says only "already booked" leaves the day and its source to be found by probing; the
  coverage names both."""

  async def test_names_the_migrated_ledger_when_its_last_imported_voucher_sets_the_day(self, books: Books) -> None:
    books.migrated = "2026-11-13"
    # A hand-entered voucher earlier in the range does not set it.
    books.hand_vouchers("2026-11-02")
    assert await books.coverage("2026-10-29") == LedgerCoverage("2026-11-13", "migrated_ledger")

  async def test_names_the_hand_entered_voucher_that_sets_the_day(self, books: Books) -> None:
    books.migrated = "2026-09-04"
    books.hand_vouchers("2026-09-12", "2026-09-30")
    assert await books.coverage("2026-09-01") == LedgerCoverage("2026-09-30", "manual_voucher", {"journal_entry_id": "je-2", "voucher_label": "A2"})

  async def test_names_the_hand_entered_voucher_on_a_tie_it_is_the_one_a_reader_can_open(self, books: Books) -> None:
    books.migrated = "2026-09-30"
    books.hand_vouchers("2026-09-30")
    assert await books.coverage("2026-09-01") == LedgerCoverage("2026-09-30", "manual_voucher", {"journal_entry_id": "je-1", "voucher_label": "A1"})

  async def test_is_none_when_nothing_from_the_day_on_is_booked_outside_the_feed(self, books: Books) -> None:
    books.migrated = "2026-09-04"
    assert await books.coverage("2026-10-17") is None


def bulk_booked(id_: str, day: str, number: int) -> FakeVoucher:
  return {
    "id": id_,
    "entry_date": day,
    "voucher_number": number,
    "bank_booking_context": [{"transaction_id": f"{id_}-row", "settlement_account": "1686"}],
  }


class TestSamlingsverifikatMadeByBulkBook:
  """It is source_type 'manual' too, but it books the rows its bank_booking_context names: counted, it refused every feed
  row of its own day or an earlier day booked after it."""

  async def test_is_not_hand_entered_coverage_of_its_day(self, books: Books) -> None:
    books.answer = fake_ledger([bulk_booked("je-bulk", "2026-11-16", 41)])
    assert await books.coverage("2026-11-01") is None

  async def test_leaves_a_hand_entered_voucher_on_the_account_to_set_the_day(self, books: Books) -> None:
    hand: FakeVoucher = {"id": "je-hand", "entry_date": "2026-11-02", "voucher_number": 30}
    books.answer = fake_ledger([hand, bulk_booked("je-bulk-1", "2026-11-16", 41), bulk_booked("je-bulk-2", "2026-11-28", 53)])
    assert await books.coverage("2026-11-01") == LedgerCoverage("2026-11-02", "manual_voucher", {"journal_entry_id": "je-hand", "voucher_label": "A30"})

  async def test_does_not_floor_a_backfill_its_rows_came_from_the_feed_which_knows_them(self, books: Books) -> None:
    books.answer = fake_ledger([bulk_booked("je-bulk", "2026-11-16", 41)])
    assert await books.through("2026-10-01") is None
