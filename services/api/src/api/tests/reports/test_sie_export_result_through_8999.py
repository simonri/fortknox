"""Port of src/lib/reports/__tests__/sie-export-result-through-8999.test.ts (crm#1869): a year whose result is booked the BAS way, one
verifikat on its last day with årets resultat (8990-8999) against the equity account and nothing else. #RES once took its line out
of 8999, so a receiving bokslut program read the result as not booked.

The file's own arithmetic, for a year without a verifikat that zeroes the result accounts: sum(#UB) + sum(#RES) = sum(#IB)."""

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from api.reports.sie_export import generate_sie_export
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True)
class Shape:
  # The form's årets resultat equity account, and the result account the year is booked through.
  equity: str
  arets: str


SHAPES = [Shape("2099", "8999"), Shape("2019", "8990")]


async def two_years(books: Books) -> dict[str, str]:
  return {year: await books.insert("fiscal_periods", name=year, period_start=f"{year}-01-01", period_end=f"{year}-12-31") for year in ("2024", "2025")}


async def link(books: Books, period_id: str, **entries: str) -> None:
  for column, entry_id in entries.items():
    await books.session.execute(text(f"UPDATE fiscal_periods SET {column} = CAST(:e AS uuid) WHERE id = CAST(:p AS uuid)"), {"e": entry_id, "p": period_id})


async def book(books: Books, shape: Shape, *, own_closing: bool = False) -> dict[str, str]:
  """2024 opens with 1 000 in the bank, sells for 400 and pays 900 in rent: a loss of 500, booked by hand on the last day. 2025 opens
  from its closing balances and has one sale. `own_closing`: our year end then zeroes every result account, 899x included."""
  years = await two_years(books)
  imported = {"fiscal_period_id": years["2024"], "source_type": "import"}
  opening = {"source_type": "opening_balance"}
  await link(
    books,
    years["2024"],
    opening_balance_entry_id=await books.verifikat("2024-01-01", ("1930", 1000, 0), ("2081", 0, 1000), **{**imported, **opening}),
  )
  await books.verifikat("2024-03-01", ("1930", 400, 0), ("3001", 0, 400), **imported)
  await books.verifikat("2024-06-01", ("5010", 900, 0), ("1930", 0, 900), **imported)
  await books.verifikat("2024-12-31", (shape.equity, 500, 0), (shape.arets, 0, 500), voucher_series="J", description="Arets resultat", **imported)
  if own_closing:
    zeroed = ("3001", 400, 0), ("5010", 0, 900), (shape.arets, 500, 0)
    await link(books, years["2024"], closing_entry_id=await books.verifikat("2024-12-31", *zeroed, **{**imported, "source_type": "year_end"}))
  carried = ("1930", 500, 0), ("2081", 0, 1000), (shape.equity, 500, 0)
  await link(books, years["2025"], opening_balance_entry_id=await books.verifikat("2025-01-01", *carried, fiscal_period_id=years["2025"], **opening))
  await books.verifikat("2025-02-01", ("1930", 200, 0), ("3001", 0, 200), fiscal_period_id=years["2025"], source_type="import")
  return years


async def records(books: Books, period_id: str, *, exclude: bool = False) -> list[str]:
  options = {"company_name": "Test AB", "org_number": "556677-8899", "program_name": "Accounted", "exclude_year_end_closing": exclude}
  file = await generate_sie_export(books.session, books.company_id, {**options, "fiscal_period_id": period_id})
  return [record for record in file.split("\r\n") if not record.startswith("#GEN ")]


def balances(made: list[str], tag: str, year: int) -> dict[str, Decimal]:
  return {
    account: Decimal(amount) for kind, of, account, amount in (r.split(" ") for r in made if re.match(r"#(IB|UB|RES) ", r)) if (kind, of) == (tag, str(year))
  }


def sums(made: list[str], year: int) -> tuple[Any, ...]:
  return tuple(sum(balances(made, tag, year).values()) for tag in ("#IB", "#UB", "#RES"))


@pytest.mark.parametrize("shape", SHAPES, ids=lambda shape: shape.arets)
class TestAYearBookedThroughAretsResultat:
  async def test_the_booked_result_stands_on_arets_resultat(self, books: Books, shape: Shape) -> None:
    made = await records(books, (await book(books, shape))["2025"])
    assert "#RAR -1 20240101 20241231" in made
    assert balances(made, "#RES", -1) == {"3001": -400, "5010": 900, shape.arets: -500}
    assert balances(made, "#UB", -1)[shape.equity] == 500

  async def test_the_year_before_sums_to_nothing_and_this_one_opens_on_it(self, books: Books, shape: Shape) -> None:
    made = await records(books, (await book(books, shape))["2025"])
    assert sums(made, -1) == (0, 0, 0)
    opening = balances(made, "#IB", 0)
    assert opening == {"1930": 500, "2081": -1000, shape.equity: 500}
    assert opening == balances(made, "#UB", -1)

  async def test_an_open_years_res_is_the_result_ub_does_not_carry_yet(self, books: Books, shape: Shape) -> None:
    opening, closing, result = sums(await records(books, (await book(books, shape))["2025"]), 0)
    assert result == -200
    assert closing + result == opening

  async def test_as_the_export_year_its_res_is_the_files_own_trans(self, books: Books, shape: Shape) -> None:
    made = await records(books, (await book(books, shape))["2024"])
    results = balances(made, "#RES", 0)
    assert results == {"3001": -400, "5010": 900, shape.arets: -500}
    assert balances(made, "#UB", 0)[shape.equity] == 500
    assert any(record.startswith('#VER "J" ') and record.endswith('"Arets resultat"') for record in made)
    opening, closing, result = sums(made, 0)
    assert (closing + result, result) == (opening, 0)
    trans: dict[str, Decimal] = defaultdict(Decimal)
    for account, amount in re.findall(r"^\t#TRANS (\d+) \{\} (\S+) ", "\n".join(made), re.M):
      trans[account] += Decimal(amount)
    assert results == {account: trans[account] for account in results}

  async def test_leaving_out_the_year_end_changes_nothing(self, books: Books, shape: Shape) -> None:
    """The booking is no verifikat of the year-end chain."""
    for period_id in (await book(books, shape)).values():
      assert await records(books, period_id, exclude=True) == await records(books, period_id)

  async def test_our_own_closing_after_it_leaves_the_booked_result(self, books: Books, shape: Shape) -> None:
    years = await book(books, shape, own_closing=True)
    for period, year in (("2025", -1), ("2024", 0)):
      made = await records(books, years[period])
      assert balances(made, "#RES", year) == {"3001": -400, "5010": 900, shape.arets: -500}
      assert balances(made, "#UB", year)[shape.equity] == 500
      opening, closing, result = sums(made, year)
      assert (closing + result, result) == (opening, 0)


@pytest.mark.parametrize(("period", "year"), [("2025", -1), ("2024", 0)])
async def test_a_resultatavslut_that_closes_the_result_accounts_is_taken_out_whole(books: Books, period: str, year: int) -> None:
  """8999 carries a correction, and the closing zeroes it with the rest against 2099: #RES is the year before that on every account."""
  years = await two_years(books)
  of_2024 = {"fiscal_period_id": years["2024"]}
  await books.verifikat("2024-03-01", ("1930", 400, 0), ("3001", 0, 400), **of_2024)
  await books.verifikat("2024-04-01", ("8999", 10, 0), ("3001", 0, 10), **of_2024)
  closing = await books.verifikat("2024-12-31", ("3001", 410, 0), ("8999", 0, 10), ("2099", 0, 400), source_type="year_end", **of_2024)
  await link(books, years["2024"], closing_entry_id=closing)
  await books.verifikat("2025-02-01", ("1930", 200, 0), ("3001", 0, 200), fiscal_period_id=years["2025"])
  made = await records(books, years[period])
  # What it moved to 2099 is what #RES sums to.
  assert balances(made, "#RES", year) == {"3001": -410, "8999": 10}
  assert balances(made, "#UB", year)["2099"] == -400
