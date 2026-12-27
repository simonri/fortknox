"""The generators against Node (record_reports_api01.py, companyReports): one company over two räkenskapsår, written to the
database here and to Accounted's fake ledger there: reskontror as they stood on a past day, balans- and resultatrapport, the IB/UB continuity,
the dimension matrices, huvudboken (whole, as the view reads it and a page at a time), grundboken, resultaträkningen, kassaflödesanalysen, the SIE file, the momsdeklaration and the periodisk sammanställning."""

import functools
import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from api.reports import (
  ar_ledger,
  balansrapport,
  continuity_check,
  dimension_cross,
  dimension_pnl,
  general_ledger,
  income_statement,
  journal_register,
  kassaflodesanalys,
  periodisk_sammanstallning,
  resultatrapport,
  sie_export,
  supplier_ledger,
  vat_declaration,
)
from api.reports.dimension_cross import DimensionCrossScope
from api.reports.general_ledger_rows import parse_ledger_row_sort
from api.tests.parity.conftest import parity_diff
from api.tests.reports.conftest import REPORTS, YEARS, Books


async def _sie(books: Books, year: str, *, exclude: bool) -> str:
  options = {
    "fiscal_period_id": YEARS[year],
    "company_name": 'Bolaget "Å" AB',
    "org_number": "5566778899",
    "program_name": "Fortknox",
    "exclude_year_end_closing": exclude,
  }
  return await sie_export.generate_sie_export(books.session, books.company_id, options)


async def _ps(books: Books, period_type: str, period: int) -> dict[str, Any]:
  report = await periodisk_sammanstallning.generate_periodisk_sammanstallning(books.session, books.company_id, period_type, 2026, period)
  return await periodisk_sammanstallning.reconcile_ps_against_vat_declaration(books.session, books.company_id, report)


async def _vat(books: Books, *asked: Any, **options: Any) -> dict[str, Any]:
  declared = await vat_declaration.calculate_vat_declaration(books.session, books.company_id, *asked, **options)
  return {key: value for key, value in declared.items() if key not in ("invoiceCount", "transactionCount")}


async def _ledger(books: Books, year: str = "2026", *accounts: str, **options: Any) -> dict[str, Any]:
  return await general_ledger.generate_general_ledger(books.session, books.company_id, YEARS[year], *accounts, **options)


async def _overview(books: Books, *accounts: str, **options: Any) -> dict[str, Any]:
  return await general_ledger.generate_general_ledger_overview(books.session, books.company_id, YEARS["2026"], *accounts, **options)


async def _account_pages(books: Books) -> list[dict[str, Any]]:
  read = functools.partial(general_ledger.generate_general_ledger_account_page, books.session, books.company_id, YEARS["2026"], "1930", limit=4)
  pages = [await read()]
  while after := pages[-1]["next"]:
    pages.append(await read(after=tuple(after.values())))
  return pages


async def _arranged(books: Books, sort: str, **options: Any) -> dict[str, Any]:
  return await general_ledger.generate_general_ledger_arranged_page(
    books.session, books.company_id, YEARS["2026"], "1930", sort=parse_ledger_row_sort(sort), **options
  )


async def _register_pages(books: Books) -> list[dict[str, Any]]:
  read = functools.partial(journal_register.generate_journal_register_page, books.session, books.company_id, YEARS["2026"], limit=6)
  pages = [await read()]
  while after := pages[-1]["next"]:
    pages.append(await read(after=after))
  return pages


async def _income(books: Books, year: str = "2026", **options: Any) -> dict[str, Any]:
  return await income_statement.generate_income_statement(books.session, books.company_id, YEARS[year], **options)


WINDOW = {"from_date": "2026-02-01", "to_date": "2026-06-30"}
PROJECT = {"dimensions": {"6": "P1"}}

GENERATORS: dict[str, Callable[[Books], Awaitable[Any]]] = {
  "general_ledger": _ledger,
  "general_ledger_first_year": lambda b: _ledger(b, "2025"),
  "general_ledger_window": lambda b: _ledger(b, "2026", "1500", "3999", **WINDOW),
  "general_ledger_project": lambda b: _ledger(b, **PROJECT),
  "general_ledger_overview": _overview,
  "general_ledger_overview_window": lambda b: _overview(b, "1500", "3999", **WINDOW),
  "general_ledger_overview_project": lambda b: _overview(b, **WINDOW, **PROJECT),
  "general_ledger_account_pages": _account_pages,
  "general_ledger_arranged": lambda b: _arranged(b, "credit_desc", offset=2, limit=5),
  "general_ledger_arranged_search": lambda b: _arranged(b, "date_desc", search="2026-02", **WINDOW),
  "journal_register": lambda b: journal_register.generate_journal_register(b.session, b.company_id, YEARS["2026"]),
  "journal_register_pages": _register_pages,
  "income_statement": _income,
  "income_statement_first_year": lambda b: _income(b, "2025"),
  "income_statement_window": lambda b: _income(b, **WINDOW),
  "income_statement_project": lambda b: _income(b, **PROJECT),
  "ar_ledger": lambda b: ar_ledger.generate_ar_ledger(b.session, b.company_id, "2026-07-31", strict=True),
  "supplier_ledger": lambda b: supplier_ledger.generate_supplier_ledger(b.session, b.company_id, "2026-07-31", strict=True),
  "balansrapport": lambda b: balansrapport.generate_balansrapport(b.session, b.company_id, YEARS["2026"]),
  "balansrapport_window": lambda b: balansrapport.generate_balansrapport(b.session, b.company_id, YEARS["2026"], from_date="2026-03-01", to_date="2026-06-30"),
  "resultatrapport": lambda b: resultatrapport.generate_resultatrapport(b.session, b.company_id, YEARS["2026"]),
  "resultatrapport_window": lambda b: resultatrapport.generate_resultatrapport(
    b.session, b.company_id, YEARS["2026"], from_date="2026-02-01", to_date="2026-02-28"
  ),
  "dimension_pnl_1": lambda b: dimension_pnl.generate_dimension_pnl(b.session, b.company_id, YEARS["2026"], "1"),
  "dimension_pnl_6": lambda b: dimension_pnl.generate_dimension_pnl(b.session, b.company_id, YEARS["2026"], "6"),
  "dimension_pnl_21": lambda b: dimension_pnl.generate_dimension_pnl(b.session, b.company_id, YEARS["2026"], "21"),
  "dimension_cross": lambda b: dimension_cross.generate_dimension_cross(b.session, b.company_id, YEARS["2026"], DimensionCrossScope(dim_a="1", dim_b="6")),
  "dimension_cross_range": lambda b: dimension_cross.generate_dimension_cross(
    b.session,
    b.company_id,
    YEARS["2026"],
    DimensionCrossScope(dim_a="6", dim_b="21", account_from="3000", account_to="4999", from_date="2026-01-01", to_date="2026-02-28"),
  ),
  "continuity": lambda b: continuity_check.validate_balance_continuity(b.session, b.company_id, YEARS["2026"]),
  "continuity_first_year": lambda b: continuity_check.validate_balance_continuity(b.session, b.company_id, YEARS["2025"]),
  "kassaflodesanalys": lambda b: kassaflodesanalys.generate_kassaflodesanalys_with_statement(
    b.session, b.company_id, YEARS["2026"], include_previous_year=True
  ),
  "vat_february": lambda b: _vat(b, "monthly", 2026, 2),
  "vat_q3": lambda b: _vat(b, "quarterly", 2026, 3),
  "vat_year": lambda b: _vat(b, "yearly", 2026, 1, fiscal_period_id=YEARS["2026"]),
  "ps_february": lambda b: _ps(b, "monthly", 2),
  "ps_q1": lambda b: _ps(b, "quarterly", 1),
  "ps_empty": lambda b: _ps(b, "monthly", 11),
}
SIE_FILES = {
  "sie": ("2026", False),
  "sie_without_closing": ("2026", True),
  "sie_first_year": ("2025", False),
  "sie_first_year_without_closing": ("2025", True),
}


def test_every_recorded_report_is_compared() -> None:
  assert {*GENERATORS, *SIE_FILES} == REPORTS.keys()


@pytest.mark.asyncio
async def test_the_reports_are_accounteds(company: Books) -> None:
  found = {name: parity_diff(await generate(company), REPORTS[name], name, signed_zero=False) for name, generate in GENERATORS.items()}
  assert {name: differences for name, differences in found.items() if differences} == {}


@pytest.mark.asyncio
async def test_the_sie_files_are_accounteds(company: Books) -> None:
  for name, (year, exclude) in SIE_FILES.items():
    made = re.sub(r"(?m)^#GEN \d+", "#GEN", await _sie(company, year, exclude=exclude))
    assert made.splitlines(keepends=True) == REPORTS[name].splitlines(keepends=True), name
