"""Port of src/lib/skatteverket/__tests__/skattekonto-open-rows.test.ts, the filter and the opening date on real rows."""

from datetime import date
from typing import Any

import pytest
from api.skatteverket import skattekonto_open_rows
from api.skatteverket.skattekonto_open_rows import (
  SKATTEKONTO_ROW_OPEN,
  is_open_skattekonto_row,
  is_skattekonto_row_before_history,
  read_skattekonto_opening_date,
)
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks
from sqlalchemy import text

IB_DATE = "2026-09-01"
THROUGH = "2026-11-19"


def row(**overrides: Any) -> dict[str, Any]:
  return {"status": "booked", "journal_entry_id": None, "is_ignored": False, "transaktionsdatum": "2026-10-12", **overrides}


class TestWhichSkattekontoRowsAreOpenWork:
  def test_counts_a_carried_out_unlinked_unignored_row_dated_on_or_after_the_ib(self) -> None:
    assert is_open_skattekonto_row(row(), IB_DATE)
    assert is_open_skattekonto_row(row(transaktionsdatum=IB_DATE), IB_DATE)

  def test_leaves_out_a_row_the_ib_carries_listed_apart_instead(self) -> None:
    carried = row(transaktionsdatum="2026-08-26")
    assert not is_open_skattekonto_row(carried, IB_DATE)
    assert is_skattekonto_row_before_history(carried, IB_DATE)

  def test_counts_every_unhandled_row_when_the_account_has_no_ib(self) -> None:
    old = row(transaktionsdatum="2025-05-03")
    assert is_open_skattekonto_row(old, None)
    assert not is_skattekonto_row_before_history(old, None)

  @pytest.mark.parametrize("day", ["2026-08-26", "2026-10-12"])
  @pytest.mark.parametrize("handled", [{"journal_entry_id": "je-1"}, {"is_ignored": True}, {"status": "upcoming"}])
  def test_never_counts_a_linked_ignored_or_upcoming_row(self, day: str, handled: dict[str, Any]) -> None:
    assert not is_open_skattekonto_row(row(transaktionsdatum=day, **handled), IB_DATE)
    assert not is_skattekonto_row_before_history(row(transaktionsdatum=day, **handled), IB_DATE)


@pytest.mark.asyncio
class TestSkattekontoRowOpen:
  async def open_days(self, books: SkattekontoBooks, opening_date: str | None) -> list[str]:
    linked_to = await books.verifikat(("1630", 100, 0), ("1930", 0, 100), on="2026-10-12")
    for day in ("2026-08-26", IB_DATE, "2026-10-12"):
      await books.row(100, on=day)
      await books.row(100, on=day, is_ignored=True)
      await books.row(100, on=day, status="upcoming")
    await books.row(100, on="2026-10-12", journal_entry_id=linked_to)
    found = await books.session.execute(
      text(f"SELECT transaktionsdatum FROM skattekonto_transactions WHERE company_id = :c AND {SKATTEKONTO_ROW_OPEN} ORDER BY transaktionsdatum"),
      {"c": books.seeded.company_id, "opening_date": opening_date},
    )
    return [date.isoformat(day) for day in found.scalars()]

  async def test_filters_on_the_same_reading_with_the_ib_date_as_the_lower_bound(self, books: SkattekontoBooks) -> None:
    assert await self.open_days(books, IB_DATE) == [IB_DATE, "2026-10-12"]

  async def test_adds_no_date_bound_without_an_ib(self, books: SkattekontoBooks) -> None:
    assert await self.open_days(books, None) == ["2026-08-26", IB_DATE, "2026-10-12"]


@pytest.mark.asyncio
class TestReadSkattekontoOpeningDate:
  async def opens(self, books: SkattekontoBooks, account: str, on: str) -> None:
    await books.verifikat((account, 5000, 0), ("2099", 0, 5000), on=on, source_type="opening_balance")

  async def test_reads_the_latest_ib_on_the_companys_account_through_the_given_day(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    await books.settings(skattekonto_account="2012")
    await self.opens(books, "2012", "2025-01-01")
    await self.opens(books, "2012", "2026-01-01")
    await self.opens(books, "2012", "2027-01-01")
    await self.opens(books, "1630", "2024-01-01")
    assert await read_skattekonto_opening_date(books.session, books.seeded.company_id, through=THROUGH) == "2026-01-01"

  async def test_takes_the_account_when_the_caller_already_holds_it(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    await books.settings(skattekonto_account="2012")
    await self.opens(books, "1630", "2026-01-01")
    assert await read_skattekonto_opening_date(books.session, books.seeded.company_id, account="1630", through=THROUGH) == "2026-01-01"

  async def test_answers_none_when_the_account_has_no_ib(self, books: SkattekontoBooks) -> None:
    assert await read_skattekonto_opening_date(books.session, books.seeded.company_id, account="1630") is None

  async def test_raises_when_the_ib_cannot_be_read_so_the_caller_decides(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(*_: Any) -> None:
      raise RuntimeError("Kunde inte läsa ingående balans: boom")

    monkeypatch.setattr(skattekonto_open_rows, "find_opening_balance_floor", unreadable)
    with pytest.raises(RuntimeError, match="ingående balans"):
      await read_skattekonto_opening_date(books.session, books.seeded.company_id, account="1630")
