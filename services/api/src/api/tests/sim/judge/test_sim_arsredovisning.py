"""Port of tests/sim/arsredovisning.sim.test.ts: the årsredovisning of each closed year against the answer key: the K2
statements, the comparison year, the equity and the compliance check."""

from collections.abc import Sequence
from typing import Any, Literal

import pytest
from api.tests.sim.judge.readings import CLOSED_YEARS, KEY, STATE, assert_kronor, call, report_of

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("year", CLOSED_YEARS)]


def amount(rows: Sequence[dict[str, Any]], label: str, column: Literal["current", "previous"] = "current") -> float:
  # A heading and its one post can share a label: the post has the amount.
  row = next((row for row in rows if row["label"] == label and row["current"] is not None), None)
  assert row is not None, f'no row "{label}" in {[row["label"] for row in rows]}'
  return row[column] or 0


async def test_has_the_income_statement_the_year_gives(year: int) -> None:
  figures = KEY.years[year]
  rows = (await report_of(year))["resultatrakning"]
  assert_kronor(amount(rows, "Nettoomsättning"), figures.revenue)
  assert_kronor(amount(rows, "Handelsvaror"), -figures.stock_change)
  assert_kronor(amount(rows, "Övriga externa kostnader"), -figures.external_costs)
  assert_kronor(amount(rows, "Personalkostnader"), -figures.personnel_costs)
  assert_kronor(amount(rows, "Av- och nedskrivningar av materiella och immateriella anläggningstillgångar"), -figures.depreciation)
  assert_kronor(amount(rows, "Resultat före skatt"), figures.result_before_tax)
  assert_kronor(amount(rows, "Skatt på årets resultat"), -figures.corporate_tax)
  assert_kronor(amount(rows, "Årets resultat"), figures.result)


async def test_has_the_balance_sheet_the_year_gives_and_it_balances(year: int) -> None:
  figures = KEY.years[year]
  balansrakning = (await report_of(year))["balansrakning"]
  assert balansrakning["total_assets"] == balansrakning["total_equity_liabilities"]
  assert_kronor(balansrakning["total_assets"], figures.total_assets)
  assets, claims = balansrakning["assets"], balansrakning["equity_liabilities"]
  assert_kronor(amount(assets, "Inventarier, verktyg och installationer"), figures.tangible_assets)
  assert_kronor(amount(assets, "Färdiga varor och handelsvaror"), figures.stock)
  assert_kronor(amount(assets, "Kundfordringar"), figures.receivables)
  assert_kronor(amount(assets, "Kassa och bank"), figures.cash)
  assert_kronor(amount(claims, "Aktiekapital"), figures.share_capital)
  assert_kronor(amount(claims, "Balanserat resultat"), figures.retained_earnings)
  assert_kronor(amount(claims, "Årets resultat"), figures.result)
  assert_kronor(amount(claims, "Leverantörsskulder"), figures.supplier_payables)
  assert_kronor(amount(claims, "Skatteskulder"), figures.corporate_tax_liability + figures.pension_tax_liability)
  assert_kronor(amount(claims, "Övriga skulder"), figures.vat_liability + figures.payroll_liabilities)
  assert_kronor(amount(claims, "Upplupna kostnader och förutbetalda intäkter"), figures.accrued_vacation)


async def test_shows_the_year_before_as_the_comparison(year: int) -> None:
  previous = KEY.years.get(year - 1)
  report = await report_of(year)
  if previous is None:
    assert report["previous_period"] is None
    return
  assert_kronor(amount(report["resultatrakning"], "Nettoomsättning", "previous"), previous.revenue)
  assert_kronor(amount(report["resultatrakning"], "Årets resultat", "previous"), previous.result)
  assert_kronor(report["balansrakning"]["total_assets_previous"], previous.total_assets)


async def test_passes_the_draft_check_with_the_questions_answered(year: int) -> None:
  check = await call("gnubok_validate_arsredovisning", fiscal_period_id=STATE.fiscal_periods[year])
  assert [issue["code"] for issue in check["validation"]["issues"] if issue["severity"] == "error"] == []
