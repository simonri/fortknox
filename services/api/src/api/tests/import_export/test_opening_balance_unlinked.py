"""A year's posted ingående balans the period does not point at (port of
src/lib/import/opening-balance/__tests__/unlinked.test.ts)."""

import pytest
from api.sie.opening_balance_unlinked import find_unlinked_opening_balance
from api.tests.reports.conftest import Books, books

pytestmark = pytest.mark.asyncio


__all__ = ["books"]  # The company with its 2026.


async def found(books: Books) -> tuple[str, list[str]] | None:
  answer = await find_unlinked_opening_balance(books.session, books.company_id, "2026-01-01")
  return (answer.entry_id, sorted(line["account_number"] for line in answer.lines)) if answer else None


async def test_finds_the_posted_ib_verifikat_dated_on_the_first_day_of_the_year(books: Books) -> None:
  lines = (("1930", 400, 0), ("2081", 0, 400))
  entry_id = await books.verifikat("2026-01-01", *lines, source_type="opening_balance")
  await books.verifikat("2026-01-01", *lines)
  await books.verifikat("2026-01-01", *lines, source_type="opening_balance", status="reversed")
  await books.verifikat("2026-01-02", *lines, source_type="opening_balance")
  assert await found(books) == (entry_id, ["1930", "2081"])


async def test_is_none_when_the_year_has_no_such_verifikat(books: Books) -> None:
  await books.verifikat("2026-01-02", ("1930", 400, 0), ("2081", 0, 400), source_type="opening_balance")
  assert await found(books) is None


async def test_is_none_with_more_than_one_which_is_the_ib_is_not_for_a_report_to_guess(books: Books) -> None:
  await books.verifikat("2026-01-01", ("1930", 400, 0), source_type="opening_balance")
  await books.verifikat("2026-01-01", ("1940", 100, 0), source_type="opening_balance")
  assert await found(books) is None


async def test_is_none_when_the_verifikat_carries_a_result_line_which_must_stay_in_the_period(books: Books) -> None:
  await books.verifikat("2026-01-01", ("1930", 0, 50), ("6570", 50, 0), source_type="opening_balance")
  assert await found(books) is None
