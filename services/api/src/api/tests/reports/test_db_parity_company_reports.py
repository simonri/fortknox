"""The generators against Node (record_reports_api01.py, companyReports): one company over two räkenskapsår, written to the
database here and to Accounted's fake ledger there: reskontror as they stood on a past day, balans- and resultatrapport,
the dimension matrix, kassaflödesanalysen, the SIE file, the momsdeklaration and the periodisk sammanställning."""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from api.reports import (
  ar_ledger,
  balansrapport,
  dimension_pnl,
  kassaflodesanalys,
  periodisk_sammanstallning,
  resultatrapport,
  sie_export,
  supplier_ledger,
  vat_declaration,
)
from api.tests.parity.conftest import load_parity, parity_diff
from api.tests.reports.conftest import Books
from api.tests.vat.conftest import accounted_sql  # noqa: F401 - a fixture
from sqlalchemy import text

RECORDED = load_parity("reports/company_reports.expected.json.gz").cases[0].result
DATA, REPORTS = RECORDED["data"], RECORDED["reports"]
YEARS = {row["name"]: row["id"] for row in DATA["periods"]}

# What the tables require beyond what a report reads.
REQUIRED: dict[str, dict[str, Any]] = {
  "chart_of_accounts": {"account_type": "asset", "normal_balance": "debit"},
  "customers": {"customer_type": "eu_business"},
  "invoices": {"vat_treatment": "reverse_charge", "vat_rate": 0},
  "suppliers": {"supplier_type": "swedish_business"},
  "invoice_write_offs": {"reason": "other", "evidence_document_id": "50000000-0000-4000-8000-000000000001"},
  "supplier_invoices": {"vat_treatment": "standard_25", "subtotal": 0, "vat_amount": 0},
}


@pytest_asyncio.fixture
async def company(books: Books, accounted_sql: None) -> Books:
  # The opening-balance twins bring their own copy.
  await books.session.execute(text("DROP FUNCTION pg_temp.ledger_account_days_ready(uuid)"))
  await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": books.period_id})
  for period in DATA["periods"]:
    await books.insert("fiscal_periods", **period)
  for entry in DATA["entries"]:
    await books.insert("journal_entries", **entry)
  for number, line in enumerate(DATA["lines"]):
    await books.insert("journal_entry_lines", currency="SEK", sort_order=number, **line)
  await books.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": books.company_id})
  # Seeded with every company.
  for table in ("dimension_values", "dimensions", "chart_of_accounts"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  for table, rows in DATA["tables"].items():
    for row in rows:
      extra = {"account_group": row["account_number"][:2]} if table == "chart_of_accounts" else {}
      await books.insert(table, **{**REQUIRED.get(table, {}), **extra, **row})
  await books.session.flush()
  return books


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


GENERATORS: dict[str, Callable[[Books], Awaitable[Any]]] = {
  "ar_ledger": lambda b: ar_ledger.generate_ar_ledger(b.session, b.company_id, "2026-07-31", strict=True),
  "supplier_ledger": lambda b: supplier_ledger.generate_supplier_ledger(b.session, b.company_id, "2026-07-31", strict=True),
  "balansrapport": lambda b: balansrapport.generate_balansrapport(b.session, b.company_id, YEARS["2026"]),
  "balansrapport_window": lambda b: balansrapport.generate_balansrapport(
    b.session, b.company_id, YEARS["2026"], from_date="2026-03-01", to_date="2026-06-30"
  ),
  "resultatrapport": lambda b: resultatrapport.generate_resultatrapport(b.session, b.company_id, YEARS["2026"]),
  "resultatrapport_window": lambda b: resultatrapport.generate_resultatrapport(
    b.session, b.company_id, YEARS["2026"], from_date="2026-02-01", to_date="2026-02-28"
  ),
  "dimension_pnl_1": lambda b: dimension_pnl.generate_dimension_pnl(b.session, b.company_id, YEARS["2026"], "1"),
  "dimension_pnl_6": lambda b: dimension_pnl.generate_dimension_pnl(b.session, b.company_id, YEARS["2026"], "6"),
  "dimension_pnl_21": lambda b: dimension_pnl.generate_dimension_pnl(b.session, b.company_id, YEARS["2026"], "21"),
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
  def undated(content: str) -> list[str]:
    return re.sub(r"(?m)^#GEN .*$", "#GEN", content).splitlines(keepends=True)

  for name, (year, exclude) in SIE_FILES.items():
    assert undated(await _sie(company, year, exclude=exclude)) == undated(REPORTS[name]), name
