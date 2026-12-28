"""Port of src/lib/reports/__tests__/closed-year-statements.test.ts: every statement generator against one closed räkenskapsår.

A declaration is filed after bokslut, when the resultatavslut has zeroed classes 3-8. A generator that forgets it works on an open
year only. A new report that sums classes 3-8 gets a row in GENERATORS. The year is booked as verifikat, so the trial balance's own
views are under test as well."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest
from api.reports.income_statement import generate_income_statement
from api.reports.resultatrapport import generate_resultatrapport
from api.reports.trial_balance import ClosingEntryMode, generate_trial_balance
from api.tax.ink2.engine import generate_ink2_declaration
from api.tax.ne_bilaga.engine import generate_ne_declaration
from api.tests.reports import closed_year
from api.tests.reports.conftest import Books

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("no_tax_adjustments")]


def _booked(rows: list[dict[str, Any]], amount: str) -> Any:
  return next((row[amount] for row in rows if row["account_number"] == "3001"), 0)


@dataclass(frozen=True)
class Generator:
  run: Callable[..., Awaitable[Any]]
  revenue: Callable[[Any], Any]
  # The generator's own bottom line and what it should read, for those that compute one.
  net_result: Callable[[Any], Any] | None = None
  expected: int = 0
  entity_type: str = "aktiebolag"


GENERATORS = {
  # Operational: no dispositions, no tax.
  "resultaträkning": Generator(
    generate_income_statement,
    lambda r: _booked([row for section in r["revenue_sections"] for row in section["rows"]], "amount"),
    lambda r: r["net_result"],
    closed_year.RESULT_AFTER_FINANCIAL,
  ),
  "resultatrapport": Generator(
    generate_resultatrapport,
    lambda r: _booked([row for group in r["groups"] for row in group["rows"]], "current_period"),
    lambda r: r["net_result_current"],
    closed_year.RESULT_AFTER_FINANCIAL,
  ),
  "INK2R": Generator(generate_ink2_declaration, lambda r: r["ink2r"]["7410"], lambda r: r["ink2r"]["7450"], closed_year.NET_RESULT),
  "NE-bilaga": Generator(generate_ne_declaration, lambda r: r["rutor"]["R1"], entity_type="enskild_firma"),
}


class TestStatementGenerators:
  @pytest.mark.parametrize("name", GENERATORS)
  async def test_reports_the_years_revenue_not_zero(self, books: Books, name: str) -> None:
    generator = GENERATORS[name]
    period_id = await closed_year.book_closed_year(books, generator.entity_type)
    report = await generator.run(books.session, books.company_id, period_id)
    assert generator.revenue(report) == closed_year.REVENUE

  @pytest.mark.parametrize("name", [name for name, generator in GENERATORS.items() if generator.net_result])
  async def test_reports_its_bottom_line(self, books: Books, name: str) -> None:
    generator = GENERATORS[name]
    period_id = await closed_year.book_closed_year(books, generator.entity_type)
    assert generator.net_result
    assert generator.net_result(await generator.run(books.session, books.company_id, period_id)) == generator.expected

  @pytest.mark.parametrize("mode", ["exclude-final", "exclude-all-year-end", "include"])
  async def test_every_view_of_the_year_balances(self, books: Books, mode: ClosingEntryMode) -> None:
    """And each is what the ledger answers: the fixture other suites plant is the year booked here."""
    planted = closed_year.rows_for_mode(mode)
    assert closed_year.balances_to_zero(planted) == 0
    period_id = await closed_year.book_closed_year(books)
    booked = (await generate_trial_balance(books.session, books.company_id, period_id, closing_entry=mode))["rows"]
    assert _balances(booked) == _balances(planted)

  async def test_covers_every_generator_that_reports_a_resultatrakning(self) -> None:
    """The count is the checklist: raise it with the row of a new generator."""
    assert len(GENERATORS) == 4


def _balances(rows: Any) -> dict[str, Any]:
  balances = {row["account_number"]: row["closing_debit"] - row["closing_credit"] for row in rows}
  return {account: balance for account, balance in balances.items() if balance}


class TestBalanceSheetPresentation:
  async def test_ink2r_keeps_arets_resultat_in_fritt_eget_kapital_exactly_once(self, books: Books) -> None:
    ink2 = await self.ink2(books)
    # 2099 carries it in the closed books, so the engine must not add the computed result on top.
    assert ink2["ink2r"]["7302"] == closed_year.NET_RESULT
    assert ink2["totals"]["totalAssets"] == ink2["totals"]["totalEquityLiabilities"]

  async def test_ink2r_presents_a_credit_skattekonto_as_a_liability(self, books: Books) -> None:
    ink2 = await self.ink2(books)
    # 2512 - 2518 = 10 000, plus the reclassified 1630 credit.
    assert ink2["ink2r"]["7368"] == 10_000 + closed_year.TAX_ACCOUNT_CREDIT
    assert ink2["ink2r"]["7261"] >= 0

  async def test_ink2r_presents_an_input_vat_debit_as_a_receivable(self, books: Books) -> None:
    ink2 = await self.ink2(books)
    assert (ink2["ink2r"]["7261"], ink2["ink2r"]["7369"]) == (closed_year.INPUT_VAT_DEBIT, 0)

  @staticmethod
  async def ink2(books: Books) -> Any:
    return await generate_ink2_declaration(books.session, books.company_id, await closed_year.book_closed_year(books))
