"""Port of src/lib/bookkeeping/__tests__/feed-row-coverage.test.ts (14 cases), and the same refusal over real verifikat.

The coverage reader is replaced where the TS mocked it; "after samlingsverifikat made by bulk book" runs the real
ledger_coverage over settlement_ledger_fake, as the TS did.
"""

from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from api.bookkeeping import entry_lines, ledger_coverage, migration_coverage_end
from api.bookkeeping.feed_row_coverage import CoveredFeedRows, covered_day_message, covered_day_reason, covered_feed_rows, is_feed_connector_row
from api.bookkeeping.ledger_coverage import LedgerCoverage
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.bookkeeping.settlement_ledger_fake import FakeVoucher, fake_ledger
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SESSION: Any = object()

MIGRATED: CoveredFeedRows = {
  "settlement_account": "1686",
  "covered_through": "2026-10-15",
  "covered_by": "migrated_ledger",
  "transaction_ids": ["early"],
}
BY_HAND: CoveredFeedRows = {
  "settlement_account": "1686",
  "covered_through": "2026-10-15",
  "covered_by": "manual_voucher",
  "covering_voucher": {"journal_entry_id": "je-1", "voucher_label": "A12"},
  "transaction_ids": ["early", "same-day"],
}


def stripe(id_: str, day: str) -> dict[str, Any]:
  return {"id": id_, "date": day, "import_source": "stripe"}


def coverage(monkeypatch: pytest.MonkeyPatch, answer: Callable[[list[str]], LedgerCoverage | None]) -> Calls:
  calls = Calls()

  async def fake(*args: Any) -> LedgerCoverage | None:
    calls.args.append(args)
    return answer(args[2])

  monkeypatch.setattr(ledger_coverage, "ledger_coverage", fake)
  return calls


class TestIsFeedConnectorRow:
  def test_is_a_stripe_row_never_a_bank_bank_file_or_manual_row(self) -> None:
    assert is_feed_connector_row({"import_source": "stripe"}) is True
    assert is_feed_connector_row({}) is False
    assert not any(is_feed_connector_row({"import_source": s}) for s in (None, "camt053", "csv_seb", "enable_banking", "manual"))


@pytest.mark.asyncio
class TestCoveredFeedRows:
  async def test_reads_once_per_settlement_account_from_the_earliest_feed_row_and_names_every_covered_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
    found = LedgerCoverage("2026-10-15", "manual_voucher", {"journal_entry_id": "je-1", "voucher_label": "A12"})
    calls = coverage(monkeypatch, lambda _: found)
    result = await covered_feed_rows(
      SESSION,
      "company-1",
      [
        stripe("late", "2026-10-20"),
        stripe("same-day", "2026-10-15T08:00:00Z"),
        stripe("early", "2026-10-10"),
        {"id": "bank", "date": "2026-10-01", "import_source": None},
      ],
      {"late": "1686", "same-day": "1686", "early": "1686", "bank": "1930"}.get,
    )
    # The row after the covered day and the bank row are left out.
    assert result == [BY_HAND]
    assert calls.args == [(SESSION, "company-1", ["1686"], "2026-10-10")]

  async def test_answers_each_settlement_account_with_its_own_day_and_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = coverage(monkeypatch, lambda accounts: LedgerCoverage("2026-10-15", "migrated_ledger") if accounts[0] == "1686" else None)
    rows = [stripe("early", "2026-10-10"), stripe("other", "2026-10-10")]
    assert await covered_feed_rows(SESSION, "company-1", rows, {"early": "1686", "other": "1687"}.get) == [MIGRATED]
    assert len(calls.args) == 2

  async def test_lets_a_feed_row_after_the_covered_day_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
    coverage(monkeypatch, lambda _: LedgerCoverage("2026-10-15", "migrated_ledger"))
    assert await covered_feed_rows(SESSION, "company-1", [stripe("late", "2026-10-20T00:00:00Z")], {"late": "1686"}.get) == []

  async def test_answers_nothing_without_reading_when_nothing_is_covered_or_no_row_is_a_feed_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
    coverage(monkeypatch, lambda _: None)
    assert await covered_feed_rows(SESSION, "company-1", [stripe("a", "2026-10-01")], {"a": "1686"}.get) == []
    calls = coverage(monkeypatch, lambda _: None)
    assert await covered_feed_rows(SESSION, "company-1", [{"id": "b", "date": "2026-10-01", "import_source": None}], {"b": "1930"}.get) == []
    assert calls.args == []


def bulk_booked(id_: str, day: str, number: int) -> FakeVoucher:
  return {
    "id": id_,
    "entry_date": day,
    "voucher_number": number,
    "bank_booking_context": [{"transaction_id": f"{id_}-row", "settlement_account": "1686"}],
  }


@pytest.mark.asyncio
class TestCoveredFeedRowsAfterSamlingsverifikatMadeByBulkBook:
  """Stripe day vouchers staged per day (sales, then fees) and approved in any order: each samlingsverifikat bulk book
  posted counted as a hand-entered voucher on 1686, so the fees of its own day and every earlier day were refused after
  it. Run over the real ledger_coverage."""

  async def covered(self, monkeypatch: pytest.MonkeyPatch, vouchers: list[FakeVoucher], *rows: dict[str, Any]) -> list[CoveredFeedRows]:
    replace(monkeypatch, migration_coverage_end, "fetch_migration_coverage_end", returns=None)
    monkeypatch.setattr(entry_lines, "fetch_entry_lines", fake_ledger(vouchers))
    return await covered_feed_rows(SESSION, "company-1", rows, lambda _: "1686")

  async def test_books_a_second_samlingsverifikat_for_the_same_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # The day's sales are booked; its fees come next.
    assert await self.covered(monkeypatch, [bulk_booked("je-sales", "2026-11-16", 41)], stripe("fee", "2026-11-16")) == []

  async def test_books_an_earlier_day_after_a_later_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
    booked = [bulk_booked("je-16", "2026-11-16", 41), bulk_booked("je-28", "2026-11-28", 53)]
    assert await self.covered(monkeypatch, booked, stripe("sale", "2026-11-02"), stripe("fee", "2026-11-02")) == []

  async def test_still_refuses_the_days_a_hand_entered_verifikat_on_the_account_holds(self, monkeypatch: pytest.MonkeyPatch) -> None:
    result = await self.covered(
      monkeypatch,
      [{"id": "je-hand", "entry_date": "2026-11-10", "voucher_number": 35}, bulk_booked("je-16", "2026-11-16", 41)],
      stripe("held", "2026-11-02"),
      stripe("same-day", "2026-11-10"),
      stripe("after", "2026-11-12"),
    )
    assert result == [
      {
        "settlement_account": "1686",
        "covered_through": "2026-11-10",
        "covered_by": "manual_voucher",
        "covering_voucher": {"journal_entry_id": "je-hand", "voucher_label": "A35"},
        "transaction_ids": ["held", "same-day"],
      }
    ]


@pytest.mark.asyncio
async def test_over_real_verifikat_the_hand_entered_one_and_the_migrated_ledger_hold_their_days(session: AsyncSession) -> None:
  s = await seed_company(session)
  on_1686 = (Line("1686", debit_amount=100), Line("3001", credit_amount=100))
  hand = await insert_posted_journal_entry(session, s, entry_date=date(2026, 5, 10), voucher_number=1, lines=on_1686)
  rows = [stripe("held", "2026-05-02"), stripe("after", "2026-05-11")]

  [by_hand] = await covered_feed_rows(session, s.company_id, rows, lambda _: "1686")
  assert (by_hand["covered_through"], by_hand["covered_by"], by_hand["transaction_ids"]) == ("2026-05-10", "manual_voucher", ["held"])
  assert by_hand["covering_voucher"]["journal_entry_id"] == str(hand)
  # Another settlement account holds nothing, and neither does a voucher before the earliest feed row.
  assert await covered_feed_rows(session, s.company_id, rows, lambda _: "1687") == []
  assert await covered_feed_rows(session, s.company_id, rows[1:], lambda _: "1686") == []

  # The migrated ledger reaches further, on whatever account; its import must be in place.
  await insert_posted_journal_entry(session, s, entry_date=date(2026, 5, 20), voucher_number=2, source_type="import")
  [migrated] = await covered_feed_rows(session, s.company_id, rows, lambda _: "1687")
  assert (migrated["covered_through"], migrated["covered_by"], migrated["transaction_ids"]) == ("2026-05-20", "migrated_ledger", ["held", "after"])
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("UPDATE sie_imports SET job_kind = 'import', job_state = 'undoing', job_phase = 'finalize' WHERE company_id = :c"), {"c": s.company_id}
  )
  assert await covered_feed_rows(session, s.company_id, rows, lambda _: "1687") == []


class TestCoveredDayReason:
  def test_names_the_migrated_ledger_and_its_last_day(self) -> None:
    reason = covered_day_reason(MIGRATED)
    assert reason["sv"] == (
      "Bokföringen du importerade från ditt förra program når till och med 2026-10-15 (dess sista verifikat). "
      + "Transaktioner som hämtats till konto 1686 räknas som redan bokförda där till och med den dagen."
    )
    assert "reaches 2026-10-15 (its last imported verifikat, on any account)" in reason["en"]

  def test_names_the_hand_entered_verifikat_on_the_settlement_account(self) -> None:
    reason = covered_day_reason(BY_HAND)
    assert "Konto 1686 har ett manuellt verifikat daterat 2026-10-15 (A12)." in reason["sv"]
    assert "Account 1686 has a hand-entered verifikat dated 2026-10-15 (A12)." in reason["en"]


class TestCoveredDayMessage:
  def test_speaks_of_the_one_row_at_the_single_row_door(self) -> None:
    message = covered_day_message([MIGRATED], 1)
    assert "Det gäller den här raden. Länka den till verifikatet som innehåller den eller ignorera den" in message["sv"]
    assert "That holds for this row." in message["en"]

  def test_counts_the_refused_rows_of_a_selection_and_says_the_others_are_not_affected(self) -> None:
    message = covered_day_message([BY_HAND], 5)
    assert "Det gäller 2 av 5 rader i urvalet." in message["sv"]
    assert "De övriga 3 berörs inte och kan bokföras för sig." in message["sv"]
    assert "That holds for 2 of the 5 selected rows." in message["en"]
    assert "The other 3 are not affected and can be booked on their own." in message["en"]

  def test_says_so_when_every_selected_row_is_covered(self) -> None:
    message = covered_day_message([BY_HAND], 2)
    assert "Det gäller alla rader i urvalet." in message["sv"]
    assert "övriga" not in message["sv"]
