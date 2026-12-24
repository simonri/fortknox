"""Port of src/lib/salary/__tests__/vacation-balance.test.ts (4 cases), on real rows: the one read behind the v1
vacation-balance route and the MCP tool gnubok_get_vacation_balance. The earning-year day value, the open-year pick, the
company scope and the failed read are pinned here too."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.salary import vacation_balance
from api.salary.vacation_balance import read_vacation_balance
from api.tests.salary.conftest import insert_employee, insert_row, insert_run, insert_run_employee, rename_table
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMPLOYEE: dict[str, Any] = {
  "vacation_rule": "procentregeln",
  "vacation_days_per_year": 25,
  "semestertillagg_rate": 0.0043,
  "salary_type": "monthly",
  "monthly_salary": 30000,
  "employment_degree": 100,
  "hours_per_week": 40,
  "workdays_per_week": 5,
}


class Ledger:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def employee(self, **values: Any) -> UUID:
    return await insert_employee(self.session, self.company, self.user.id, **{**EMPLOYEE, **values})

  async def balance(self, employee: UUID, **values: Any) -> UUID:
    row = {
      "company_id": self.company,
      "employee_id": employee,
      "vacation_year_start": date(2026, 4, 1),
      "entitled_days": 25,
      "accrued_days": 12.5,
      "taken_days": 10,
      "saved_days": json.dumps({"2024": 3, "2025": 5}),
      "saved_days_taken": json.dumps({"2024": 1}),
      **values,
    }
    return await insert_row(self.session, "employee_vacation_balances", row)

  async def read(self, employee: UUID | str) -> Any:
    return await read_vacation_balance(self.session, company_id=self.company, employee_id=str(employee))

  async def data(self, employee: UUID) -> dict[str, Any]:
    result = await self.read(employee)
    assert result["ok"], result
    return result["data"]


@pytest_asyncio.fixture
async def ledger(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Ledger:
  monkeypatch.setattr(vacation_balance, "today_iso_stockholm", lambda: "2026-06-15")
  return Ledger(session, company, user)


class TestReadVacationBalance:
  async def test_answers_remaining_days_the_sparade_dagar_still_held_and_a_sek_estimate(self, ledger: Ledger) -> None:
    employee = await ledger.employee()
    balance = await ledger.balance(employee)
    assert await ledger.data(employee) == {
      "employee_vacation_balance_id": str(balance),
      "employee_id": str(employee),
      "vacation_year_start": "2026-04-01",
      "entitled_days": 25,
      "accrued_days": 12.5,
      "taken_days": 10,
      "remaining_days": 15,
      "remaining_days_off": 15,
      "saved_days": {"2024": 2, "2025": 5},
      "saved_days_total": 7,
      "saved_days_taken": {"2024": 1},
      "unpaid_days": 0,
      "advance_days": 0,
      "forced_payout_days": 0,
      # Hired this year, no earning year held: 30 000 x 12 x 12 % / 25 = 1 728 a day, 22 days.
      "estimated_liability_sek": 38016,
    }

  async def test_answers_the_days_still_to_take_off_fewer_than_the_paid_days_on_a_short_week(self, ledger: Ledger) -> None:
    """25 paid days at four days a week are 20 days off, so 15 paid days are 12."""
    employee = await ledger.employee(workdays_per_week=4)
    await ledger.balance(employee)
    data = await ledger.data(employee)
    assert (data["remaining_days"], data["remaining_days_off"]) == (15, 12)

  async def test_floors_the_estimate_at_zero_for_an_overdrawn_balance(self, ledger: Ledger) -> None:
    employee = await ledger.employee()
    await ledger.balance(employee, taken_days=40, saved_days="{}", saved_days_taken="{}")
    data = await ledger.data(employee)
    assert (data["remaining_days"], data["estimated_liability_sek"]) == (-15, 0)

  async def test_tells_a_wrong_employee_from_a_missing_ledger_row(self, ledger: Ledger) -> None:
    for wrong in (uuid4(), "emp-1"):
      assert await ledger.read(wrong) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}
    unseeded = await ledger.employee()
    assert await ledger.read(unseeded) == {"ok": False, "code": "VACATION_BALANCE_NOT_FOUND"}

  async def test_another_companys_employee_is_not_found(self, ledger: Ledger) -> None:
    other = await insert_employee(ledger.session, await make_company(ledger.session, ledger.user, active=False), ledger.user.id)
    assert await ledger.read(other) == {"ok": False, "code": "EMPLOYEE_NOT_FOUND"}

  async def test_reads_the_latest_open_year(self, ledger: Ledger) -> None:
    employee = await ledger.employee()
    await ledger.balance(employee, vacation_year_start=date(2024, 4, 1))
    latest = await ledger.balance(employee, vacation_year_start=date(2025, 4, 1))
    await ledger.balance(employee, status="closed")
    assert (await ledger.data(employee))["employee_vacation_balance_id"] == str(latest)

  async def test_procentregeln_prices_a_day_at_the_earning_years_pay_not_todays_salary(self, ledger: Ledger) -> None:
    """16 b §: a 2025 of 12 x 25 000 kr is 12 % of 300 000 over 25 days, 1 440 kr a day; today's 30 000 would say 1 728."""
    employee = await ledger.employee(employment_start=date(2024, 1, 1))
    await ledger.balance(employee)
    breakdown = json.dumps({"steps": [{"label": "Semesteravsättning (procentregeln 12 %)", "input": {"vacation_basis": 25000}}]})
    for month in range(1, 13):
      run = await insert_run(ledger.session, ledger.company, ledger.user.id, period_year=2025, period_month=month, status="approved")
      await insert_run_employee(ledger.session, ledger.company, run, employee, calculation_breakdown=breakdown)
    await ledger.session.execute(text("UPDATE company_settings SET salary_vacation_year_basis = 'calendar' WHERE company_id = :c"), {"c": ledger.company})
    assert (await ledger.data(employee))["estimated_liability_sek"] == 22 * 1440

  async def test_prices_sammaloneregeln_at_the_companys_day_value_convention(self, ledger: Ledger) -> None:
    """4,6 % of 30 000 plus the 0,43 % tillägg is 1 509 kr a day."""
    employee = await ledger.employee(vacation_rule="sammaloneregeln")
    await ledger.balance(employee)
    statutory = (await ledger.data(employee))["estimated_liability_sek"]
    await ledger.session.execute(
      text("UPDATE company_settings SET salary_calculation_policy = CAST(:p AS jsonb) WHERE company_id = :c"),
      {"c": ledger.company, "p": json.dumps({"vacation_day_value": "percent_4_6"})},
    )
    assert (await ledger.data(employee))["estimated_liability_sek"] == 22 * 1509 != statutory

  @pytest.mark.parametrize("table", ["employees", "employee_vacation_balances", "salary_run_employees"])
  async def test_a_failed_read_is_an_internal_error(self, ledger: Ledger, table: str) -> None:
    employee = await ledger.employee()
    await ledger.balance(employee)
    await rename_table(ledger.session, table)
    result = await ledger.read(employee)
    assert (result["ok"], result["code"]) == (False, "INTERNAL_ERROR")
