"""Port of src/lib/reports/__tests__/latest-vouchers.test.ts, over real verifikat where the TS queued the SQL function's answer."""

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from api.common.db_error import DatabaseError
from api.reports import latest_vouchers
from api.reports.latest_vouchers import LATEST_VOUCHERS_LABEL, format_latest_vouchers, get_latest_posted_vouchers
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MESSAGES = Path(__file__).parents[6] / "apps/web/src/messages"


async def latest(books: Books, to_date: str = "2026-12-31", **window: str) -> list[tuple[str, int]]:
  rows = await get_latest_posted_vouchers(books.session, books.company_id, books.period_id, to_date=to_date, **window)
  assert all(set(row) == {"series", "last_number"} for row in rows)
  return [(row["series"], row["last_number"]) for row in rows]


async def voucher(books: Books, day: str, number: int, series: str = "A", **columns: Any) -> None:
  await books.verifikat(day, ("1930", 1, 0), ("3001", 0, 1), voucher_series=series, voucher_number=number, **columns)


@pytest.mark.asyncio
class TestLatestPostedVouchers:
  async def test_the_highest_number_per_series_sorted_by_series(self, books: Books) -> None:
    for series, number in (("Ä", 2), ("B", 37), ("A", 213), ("A", 214), ("Å", 1)):
      await voucher(books, "2026-02-01", number, series)
    assert await latest(books) == [("A", 214), ("B", 37), ("Å", 1), ("Ä", 2)]

  async def test_nothing_posted_is_an_empty_list(self, books: Books) -> None:
    await voucher(books, "2026-02-01", 0, status="draft")
    assert await latest(books) == []

  async def test_without_a_from_date_only_the_end_bounds_the_window(self, books: Books) -> None:
    await voucher(books, "2026-01-01", 9)
    await voucher(books, "2026-03-31", 5)
    await voucher(books, "2026-04-01", 12)
    assert await latest(books, "2026-03-31") == [("A", 9)]

  async def test_a_from_date_bounds_it_below_too(self, books: Books) -> None:
    await voucher(books, "2026-01-31", 9)
    await voucher(books, "2026-02-01", 5)
    await voucher(books, "2026-04-01", 12)
    assert await latest(books, "2026-03-31", from_date="2026-02-01") == [("A", 5)]

  async def test_a_number_that_arrives_as_text_is_read_as_one(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def text_rows(*_: Any) -> list[dict[str, Any]]:
      return [{"voucher_series": "A", "last_number": "9"}]

    monkeypatch.setattr(latest_vouchers, "latest_posted_vouchers", text_rows)
    assert await latest(books) == [("A", 9)]

  async def test_a_failed_read_raises_for_the_caller_to_decide(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_read(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT no_such_column FROM journal_entries"))

    monkeypatch.setattr(latest_vouchers, "latest_posted_vouchers", failing_read)
    with pytest.raises(DatabaseError, match="latest_posted_vouchers failed: .*no_such_column"):
      await latest(books)
    # A report header swallows it, and goes on reading on the same transaction.
    shown = await latest_vouchers.latest_vouchers_or_none_shown(books.session, books.company_id, books.period_id, to_date=date.max.isoformat())
    assert shown == []
    assert (await books.session.execute(text("SELECT 1"))).scalar_one() == 1


class TestFormat:
  def test_joins_series_and_number_with_a_comma(self) -> None:
    assert format_latest_vouchers([{"series": "A", "last_number": 214}, {"series": "B", "last_number": 37}]) == "A 214, B 37"

  def test_an_empty_list_has_no_line(self) -> None:
    assert format_latest_vouchers([]) is None

  def test_no_list_has_no_line(self) -> None:
    assert format_latest_vouchers(None) is None

  def test_the_label_says_posted_not_allocated(self) -> None:
    assert LATEST_VOUCHERS_LABEL == "Senaste bokförda verifikat"

  def test_the_web_label_is_the_same_in_both_languages(self) -> None:
    labels = {locale: json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))["reports"]["latest_posted_vouchers"] for locale in ("sv", "en")}
    assert labels == {"sv": LATEST_VOUCHERS_LABEL, "en": "Latest posted vouchers"}
