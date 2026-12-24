"""Port of src/lib/salary/__tests__/payslip-line-sign.test.ts (24 cases): a deduction row is negative, and a positive
row on a nettolöneavdrag repays the employee, in the pay calculation and in the voucher alike. A sign no row can mean
is refused at the door, as the voucher refused it later."""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.engine import validate_balance
from api.models.user import User
from api.salary.calculation_engine import calculate_salary
from api.salary.payslip_lines import create_payslip_line, update_payslip_line
from api.salary.salary_entries import build_salary_run_entry_lines, salary_run_data_from_rows
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_run, insert_run_employee
from api.tests.salary.engine_support import CONFIG_2026, matches, mock_personnummer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  mock_personnummer(monkeypatch)


def engine_line(item_type: str, amount: float, **flags: bool) -> dict[str, Any]:
  return {
    "itemType": item_type,
    "amount": amount,
    "isTaxable": False,
    "isAvgiftBasis": False,
    "isVacationBasis": False,
    "isGrossDeduction": False,
    "isNetDeduction": False,
    **flags,
  }


def net(item_type: str, amount: float) -> dict[str, Any]:
  return engine_line(item_type, amount, isNetDeduction=True)


def gross(amount: float) -> dict[str, Any]:
  return engine_line("gross_deduction_other", amount, isTaxable=True, isAvgiftBasis=True, isGrossDeduction=True)


def voucher(*lines: dict[str, Any]) -> tuple[dict[str, Any], bool, dict[str, dict[str, Any]]]:
  """A 40 000 kr month without a tax table (30 %) carrying `lines`: the engine's result, whether the salary voucher
  balances, and its lines by account."""
  result = calculate_salary(
    {
      "employmentType": "employee",
      "salaryType": "monthly",
      "monthlySalary": 40000,
      "employmentDegree": 100,
      "taxTableNumber": None,
      "taxColumn": 1,
      "isSidoinkomst": False,
      "jamkningPercentage": None,
      "jamkningValidFrom": None,
      "jamkningValidTo": None,
      "fSkattStatus": "a_skatt",
      "personnummer": "mock",
      "paymentDate": "2026-09-25",
      "vacationRule": "procentregeln",
      "vacationDaysPerYear": 25,
      "semestertillaggRate": 0.0043,
      "vaxaStodEligible": False,
      "vaxaStodStart": None,
      "vaxaStodEnd": None,
      "lineItems": list(lines),
    },
    CONFIG_2026,
    [],
  )
  stored = [
    {
      "item_type": li["itemType"],
      "amount": li["amount"],
      "account_number": None,
      "is_net_deduction": li["isNetDeduction"],
      "is_gross_deduction": li["isGrossDeduction"],
    }
    for li in [engine_line("monthly_salary", 40000), *lines]
  ]
  roster_row = {
    "employee_id": "e1",
    "gross_salary": result["grossSalary"],
    "tax_withheld": result["taxWithheld"],
    "net_salary": result["netSalary"],
    "avgifter_amount": result["avgifterAmount"],
    "avgifter_basis": result["avgifterBasis"],
    "avgifter_rate": result["avgifterRate"],
    "avgifter_category": result["avgifterCategory"],
    "vacation_accrual": result["vacationAccrual"],
    "vacation_accrual_avgifter": result["vacationAccrualAvgifter"],
    "employee": {"employment_type": "employee", "personnel_category": "tjansteman", "default_dimensions": None, "f_skatt_status": "a_skatt"},
    "line_items": stored,
  }
  run = {
    "id": "r1",
    "period_year": 2026,
    "period_month": 9,
    "payment_date": "2026-09-25",
    "voucher_series": "A",
    "calculation_params": {"avgifterTotal": 0.3142, "avgifterYouthSalaryCap": 25000, "slpRate": 0.2426},
  }
  built = build_salary_run_entry_lines(salary_run_data_from_rows(run, [roster_row]), "Lön", "1930")["salaryLines"]
  balanced, _debit, _credit = validate_balance(built)
  return result, balanced, {line["account_number"]: line for line in reversed(built)}


class TestANettoloneavdrag:
  def test_withheld_the_pay_drops_and_the_account_is_credited(self) -> None:
    result, balanced, lines = voucher(net("net_deduction_other", -500))
    assert matches(result, {"grossSalary": 40000, "taxWithheld": 12000, "netDeductions": 500, "netSalary": 27500})
    assert balanced
    assert matches(lines["2799"], {"debit_amount": 0, "credit_amount": 500})

  def test_repaid_the_pay_rises_and_the_account_is_debited_so_the_voucher_balances(self) -> None:
    result, balanced, lines = voucher(net("net_deduction_other", 500))
    assert matches(result, {"grossSalary": 40000, "taxWithheld": 12000, "netDeductions": -500, "netSalary": 28500})
    assert balanced
    assert matches(lines["2799"], {"debit_amount": 500, "credit_amount": 0})
    assert lines["1930"]["credit_amount"] == 28500

  def test_a_withheld_and_a_repaid_row_net_off(self) -> None:
    result, balanced, _ = voucher(net("net_deduction_other", -500), net("net_deduction_advance", 200))
    assert matches(result, {"netDeductions": 300, "netSalary": 27700})
    assert balanced


class TestABruttoloneavdrag:
  def test_lowers_the_pay_with_its_sign(self) -> None:
    result, balanced, _ = voucher(gross(-1000))
    assert matches(result, {"grossDeductions": 1000, "grossSalary": 39000})
    assert balanced

  def test_a_positive_row_which_the_doors_now_refuse_is_never_read_as_a_deduction(self) -> None:
    result, balanced, _ = voucher(gross(1000))
    assert matches(result, {"grossDeductions": -1000, "grossSalary": 41000})
    assert balanced


class TestAKostnadsersattning:
  def test_rides_on_the_payout(self) -> None:
    result, balanced, _ = voucher(engine_line("mileage_taxfree", 300))
    assert matches(result, {"taxFreeReimbursements": 300, "netSalary": 28300})
    assert balanced

  @pytest.mark.parametrize("item_type", ["mileage_taxfree", "traktamente_taxfree"])
  def test_negative_which_the_doors_now_refuse_still_balances_the_voucher(self, item_type: str) -> None:
    result, balanced, _ = voucher(engine_line(item_type, -300))
    assert matches(result, {"taxFreeReimbursements": -300, "netSalary": 27700})
    assert balanced


@pytest.mark.asyncio
class TestTheLineCommands:
  async def _draft(self, session: AsyncSession, company: UUID, user: User) -> tuple[str, UUID]:
    run_id = await insert_run(session, company, user.id, period_month=9)
    employee_id = await insert_employee(session, company, user.id)
    return str(run_id), await insert_run_employee(session, company, run_id, employee_id)

  async def _create(self, session: AsyncSession, company: UUID, user: User, item_type: str, amount: float) -> dict[str, Any]:
    run_id, sre = await self._draft(session, company, user)
    return await create_payslip_line(
      session,
      company_id=company,
      salary_run_id=run_id,
      target={"salaryRunEmployeeId": str(sre)},
      body={"item_type": item_type, "description": "x", "amount": amount, "sort_order": 0},
    )

  @pytest.mark.parametrize(
    ("item_type", "amount"),
    [
      ("mileage_taxfree", -300),
      ("traktamente_taxfree", -300),
      ("expense_reimbursement", -300),
      ("benefit_meals", -100),
      ("benefit_other", -100),
      ("gross_deduction_other", 1000),
      ("gross_deduction_pension", 1000),
    ],
  )
  async def test_refuse_a_sign_the_row_cannot_mean(self, session: AsyncSession, company: UUID, user: User, item_type: str, amount: float) -> None:
    result = await self._create(session, company, user, item_type, amount)
    assert (result["ok"], result["code"], result["details"]["field"]) == (False, "VALIDATION_ERROR", "amount")

  @pytest.mark.parametrize(
    ("item_type", "amount"),
    [
      ("net_deduction_other", 500),
      ("net_deduction_other", -500),
      ("gross_deduction_other", -500),
      ("mileage_taxfree", 300),
      ("benefit_other", 100),
      ("correction", -500),
      ("other", -500),
      ("bonus", 500),
    ],
  )
  async def test_accept_a_sign_the_row_can_mean(self, session: AsyncSession, company: UUID, user: User, item_type: str, amount: float) -> None:
    assert (await self._create(session, company, user, item_type, amount))["ok"] is True

  async def test_refuse_a_patch_that_turns_the_sign_and_leave_an_unrelated_edit_of_an_old_row_alone(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    run_id, sre = await self._draft(session, company, user)
    line_id = str(
      await insert_line_item(
        session, company, sre, item_type="mileage_taxfree", description="x", amount=300, is_taxable=False, is_avgift_basis=False, is_vacation_basis=False
      )
    )
    turned = await update_payslip_line(session, company_id=company, salary_run_id=run_id, line_id=line_id, patch={"amount": -300})
    assert (turned["ok"], turned["code"], turned["details"]["field"]) == (False, "VALIDATION_ERROR", "amount")
    await session.execute(text("UPDATE salary_line_items SET amount = -300 WHERE id = :id"), {"id": line_id})
    unrelated = await update_payslip_line(session, company_id=company, salary_run_id=run_id, line_id=line_id, patch={"description": "Ny text"})
    assert unrelated["ok"] is True
