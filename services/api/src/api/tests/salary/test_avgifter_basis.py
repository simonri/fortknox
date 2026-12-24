"""Port of src/lib/salary/__tests__/avgifter-basis.test.ts (8 cases): the avgifter the report states per category are
the ones the AGI declares: same category, cap split, overrides and whole-krona computation, in the month the AGI files the
pay (the payment date). TestReadsTheCompanysRuns runs the read, which the TS mocked, against real rows."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.avgifter_basis import AvgifterBasisReport, build_avgifter_basis, generate_avgifter_basis
from api.salary.declared_avgifter import declared_avgifter_for_run
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

PARAMS = {"avgifterTotal": 0.3142, "avgifterReduced65plus": 0.1021, "avgifterYouthRate": 0.2081, "avgifterYouthSalaryCap": 25000}
RUN = {"run_id": "run-sep", "period_year": 2026, "period_month": 9, "payment_date": "2026-09-25", "status": "booked", "calculation_params": PARAMS}


def row(**fields: Any) -> dict[str, Any]:
  return {
    "id": "r",
    "avgifter_basis": 30000,
    "avgifter_amount": 9426,
    "avgifter_rate": 0.3142,
    "avgifter_category": "standard",
    "avgifter_basis_override": None,
    "avgifter_amount_override": None,
    "removed_from_agi": False,
    "employee": {"f_skatt_status": "a_skatt"},
    **RUN,
    **fields,
  }


def report(*rows: dict[str, Any], year: int = 2026) -> AvgifterBasisReport:
  return build_avgifter_basis(rows, year)


def totals(result: AvgifterBasisReport) -> tuple[float, float]:
  return result.totals.total_basis, result.totals.total_amount


class TestGenerateAvgifterBasis:
  def test_splits_a_youth_payslip_at_the_cap_as_the_agi_does(self) -> None:
    youth = row(avgifter_rate=0.2081, avgifter_category="youth", avgifter_amount=6773.5)
    result = report(youth)
    assert [(r.category, r.basis, r.amount, r.employee_count) for r in result.rows] == [("standard", 5000, 1571, 1), ("youth", 25000, 5202, 1)]
    declared = declared_avgifter_for_run([youth], PARAMS)
    assert totals(result) == (declared.total_underlag, declared.total_amount)

  def test_states_an_override_to_0_as_nothing_not_the_calculated_figures(self) -> None:
    result = report(row(avgifter_basis_override=0, avgifter_amount_override=0))
    assert sum(r.amount for r in result.rows) == 0
    assert totals(result) == (0, 0)

  def test_computes_whole_kronor_per_sats_not_ore_per_employee(self) -> None:
    assert totals(report(*[row(id=f"r{i}", avgifter_basis=30000.99, avgifter_amount=9426.31) for i in range(4)])) == (120000, 37704)

  def test_reads_the_stored_category_first_a_legacy_vaxa_stod_row_is_standard(self) -> None:
    assert [r.category for r in report(row(avgifter_rate=0.1021, avgifter_category="vaxa_stod", avgifter_amount=3063)).rows] == ["standard"]

  def test_leaves_an_f_skatt_payee_and_a_borttag_out_as_the_agi_does(self) -> None:
    assert totals(report(row(id="f", employee={"f_skatt_status": "f_skatt"}), row(id="gone", removed_from_agi=True))) == (0, 0)

  def test_files_pay_in_the_month_it_was_paid(self) -> None:
    december_paid_january = {"run_id": "run-dec", "period_month": 12, "payment_date": "2027-01-25"}
    august_paid_september = {"run_id": "run-aug", "period_month": 8, "payment_date": "2026-09-25"}
    rows = [row(id="a", **august_paid_september), row(id="b", **december_paid_january)]
    assert [(r.period_year, r.period_month) for r in report(*rows).rows] == [(2026, 9)]
    assert [r.period_month for r in report(*rows, year=2027).rows] == [1]

  def test_counts_only_booked_runs(self) -> None:
    assert report(row(status="approved")).rows == []

  def test_sums_two_runs_of_one_month_in_one_row_per_category(self) -> None:
    rows = report(row(id="a", run_id="r1"), row(id="b", run_id="r2")).rows
    assert [(r.category, r.basis, r.amount, r.employee_count) for r in rows] == [("standard", 60000, 18852, 2)]


class TestReadsTheCompanysRuns:
  @pytest.mark.asyncio
  async def test_the_booked_runs_of_the_company_only(self, session: AsyncSession, company: UUID, user: User) -> None:
    async def booked(company_id: UUID, basis: int, status: str = "booked", month: int = 9) -> None:
      run_id = await insert_run(session, company_id, user.id, period_month=month, status=status, calculation_params=json.dumps(PARAMS))
      employee = await insert_employee(session, company_id, user.id, f_skatt_status="a_skatt", personnummer=f"1902030400{month:02d}")
      await insert_run_employee(
        session, company_id, run_id, employee, avgifter_basis=basis, avgifter_amount=basis * 0.3142, avgifter_rate=0.3142, avgifter_category="standard"
      )

    await booked(company, 30000)
    await booked(company, 40000, status="approved", month=10)
    await booked(await make_company(session, user), 50000)
    result = await generate_avgifter_basis(session, company, 2026)
    assert [(r.period_month, r.category, r.category_label, r.rate, r.basis, r.amount, r.employee_count) for r in result.rows] == [
      (9, "standard", "Standard (31,42%)", 0.3142, 30000, 9426, 1)
    ]
    assert (result.year, *totals(result)) == (2026, 30000, 9426)
