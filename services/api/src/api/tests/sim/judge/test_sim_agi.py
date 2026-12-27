"""Port of tests/sim/agi.sim.test.ts: every arbetsgivardeklaration against the salaries and the official tax tables, then
the year's declarations against the personnel costs in the ledger: payroll and the books must tell one story."""

import re
from collections import defaultdict
from collections.abc import Collection, Iterable
from typing import Any

import pytest
from api.salary.avgifter_basis import generate_avgifter_basis
from api.tests.sim.answer_key import PayrollMonth
from api.tests.sim.judge.readings import CLOSED_YEARS, COMPANY, KEY, STATE, assert_ore, trial_balance
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

MONTHS = list(KEY.payroll.values())


async def declaration(month: PayrollMonth) -> dict[str, Any]:
  async with COMPANY.doors.session() as session:
    found = await session.execute(
      text("""
        SELECT xml_content, total_gross, total_tax, total_avgifter, employee_count
          FROM agi_declarations
         WHERE company_id = CAST(:c AS uuid) AND period_year = :year AND period_month = :month
      """),
      {"c": STATE.company_id, "year": month.year, "month": month.month},
    )
    return dict(found.mappings().one())


def field(xml: str, code: str) -> list[float]:
  return [float(value) for value in re.findall(f'faltkod="{code}">([^<]*)<', xml)]


@pytest.mark.parametrize("month", MONTHS, ids=list(KEY.payroll))
class TestArbetsgivardeklaration:
  async def test_declares_the_gross_the_tax_and_the_avgifter_of_the_month(self, month: PayrollMonth) -> None:
    row = await declaration(month)
    assert {"gross": row["total_gross"], "tax": row["total_tax"], "avgifter": row["total_avgifter"], "people": row["employee_count"]} == {
      "gross": month.total_gross,
      "tax": month.total_tax,
      "avgifter": month.filed_avgifter,
      "people": len(month.employees),
    }

  async def test_files_the_same_figures_in_the_xml_per_person_and_in_total(self, month: PayrollMonth) -> None:
    xml = (await declaration(month))["xml_content"]
    assert field(xml, "487") == [month.filed_avgifter]
    assert field(xml, "497") == [month.total_tax]
    assert sorted(field(xml, "011")) == sorted(row.gross for row in month.employees)
    assert sorted(field(xml, "001")) == sorted(row.tax for row in month.employees)


@pytest.mark.parametrize("year", sorted({month.year for month in MONTHS}))
async def test_the_avgifter_report_states_what_each_months_declaration_filed(year: int) -> None:
  async with COMPANY.doors.session() as session:
    report = await generate_avgifter_basis(session, STATE.company_id, year)
  by_month: defaultdict[int, float] = defaultdict(float)
  for row in report.rows:
    by_month[row.period_month] += row.amount
  declared = {month.month: month.filed_avgifter for month in MONTHS if month.year == year}
  assert by_month == declared
  assert report.totals.total_amount == sum(declared.values())


def booked(rows: Iterable[dict[str, Any]], accounts: Collection[str]) -> float:
  """Debits alone: the year's closing entry credits every cost account back to zero."""
  return sum(float(row["period_debit"]) for row in rows if row["account_number"] in accounts)


@pytest.mark.parametrize("year", CLOSED_YEARS)
async def test_payroll_is_the_personnel_cost_the_year_end_accounts_carry(year: int) -> None:
  declared = [month for month in MONTHS if month.year == year]
  rows = (await trial_balance(year))["rows"]
  assert_ore(booked(rows, ("7210", "7220")), sum(month.total_gross for month in declared))
  assert_ore(booked(rows, ("7510",)), sum(month.total_avgifter for month in declared))
