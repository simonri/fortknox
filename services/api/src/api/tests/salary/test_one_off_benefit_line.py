"""Port of src/lib/salary/__tests__/one-off-benefit-line.test.ts (4 cases, crm#1349): a one-off förmån entered on the
payslip ("Lägg till rad") is the same benefit row the employee's standing benefit derives. The engine, the AGI (FK012
through resolve_taxable_benefits) and the booking read benefits by item type, never by where the row came from.

The config is the real 2026 salary_payroll_config row, read as a run reads it. The rows are what the form's
buildManualPayslipLine builds; it lives in the web app, where
apps/web/src/lib/salary/one-off-benefit-line.test.ts pins the same rows.
"""

from typing import Any

import pytest
from api.money import round_ore_double
from api.salary.benefit_payments import BenefitLine, TaxableBenefits, resolve_taxable_benefits
from api.salary.calculation_engine import calculate_salary
from api.salary.line_item_roles import payslip_line_flags
from api.salary.payroll_config import load_payroll_config, serialize_payroll_config
from api.tests.salary.engine_support import mock_personnummer
from sqlalchemy.ext.asyncio import AsyncSession

SALARY = 40000


def _rate(income_from: int, income_to: int, tax: int) -> dict[str, Any]:
  return {"tableYear": 2026, "tableNumber": 32, "columnNumber": 1, "incomeFrom": income_from, "incomeTo": income_to, "kind": "amount", "taxAmount": tax}


# Two brackets, so the tax proves the benefit entered the base.
TAX_RATES = [_rate(0, 40000, 9000), _rate(40001, 60000, 9500)]


@pytest.fixture(autouse=True)
def _personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  mock_personnummer(monkeypatch)


def engine_line(item_type: str, amount: float) -> dict[str, Any]:
  """A stored payslip row as the engine reads it, whichever door wrote it."""
  flags = payslip_line_flags(item_type)
  return {
    "itemType": item_type,
    "amount": amount,
    "isTaxable": flags["is_taxable"],
    "isAvgiftBasis": flags["is_avgift_basis"],
    "isVacationBasis": flags["is_vacation_basis"],
    "isGrossDeduction": flags["is_gross_deduction"],
    "isNetDeduction": flags["is_net_deduction"],
  }


def standing_line(item_type: str, monthly_value: float) -> dict[str, Any]:
  """The row run_calculation derives from a standing employee_benefits row."""
  return engine_line(item_type, round_ore_double(monthly_value))


def calc(config: dict[str, Any], lines: list[dict[str, Any]]) -> dict[str, Any]:
  return calculate_salary(
    {
      "employmentType": "employee",
      "salaryType": "monthly",
      "monthlySalary": SALARY,
      "employmentDegree": 100,
      "taxTableNumber": 32,
      "taxColumn": 1,
      "isSidoinkomst": False,
      "jamkningPercentage": None,
      "jamkningValidFrom": None,
      "jamkningValidTo": None,
      "fSkattStatus": "a_skatt",
      "personnummer": "mock",
      "paymentDate": "2026-10-25",
      "vacationRule": "none",
      "vacationDaysPerYear": 25,
      "semestertillaggRate": 0.0043,
      "vaxaStodEligible": False,
      "vaxaStodStart": None,
      "vaxaStodEnd": None,
      "lineItems": lines,
    },
    config,
    TAX_RATES,
  )


def taxable(item_type: str, amount: float) -> TaxableBenefits:
  resolved = resolve_taxable_benefits([BenefitLine(item_type=item_type, amount=amount)])
  assert resolved.ok
  assert resolved.benefits is not None
  return resolved.benefits


class TestAOneOffKostforman:
  @pytest.mark.asyncio
  async def test_prices_nine_dinners_at_the_year_schablon_the_calculation_froze_on_the_run(self, session: AsyncSession) -> None:
    params = serialize_payroll_config(await load_payroll_config(session, 2026))
    assert {k: params[k] for k in ("configYear", "kostformanLunch", "kostformanFrukost", "kostformanHeldag")} == {
      "configYear": 2026,
      "kostformanLunch": 124,
      "kostformanFrukost": 62,
      "kostformanHeldag": 310,
    }
    assert 9 * params["kostformanLunch"] == 1116

  @pytest.mark.asyncio
  async def test_is_taxed_in_the_avgiftsunderlag_and_not_paid_out_exactly_like_the_standing_kostforman(self, session: AsyncSession) -> None:
    config = await load_payroll_config(session, 2026)
    from_line = calc(config, [engine_line("benefit_meals", 1116)])
    from_employee = calc(config, [standing_line("benefit_meals", 1116)])
    none = calc(config, [])

    # Avgifter on cash pay plus förmånsvärde.
    assert from_line["grossSalary"] == SALARY
    assert from_line["benefitValues"] == 1116
    assert from_line["taxableIncome"] == 41116
    assert from_line["avgifterBasis"] == 41116
    assert from_line["taxWithheld"] == 9500
    # The benefit is never paid out: net is the cash pay less the tax.
    assert from_line["netSalary"] == SALARY - 9500
    assert from_line["avgifterAmount"] > none["avgifterAmount"]
    for key in ("grossSalary", "benefitValues", "taxableIncome", "avgifterBasis", "avgifterAmount", "taxWithheld", "netSalary"):
      assert from_line[key] == from_employee[key], key

  def test_reaches_the_agi_benefit_value_by_type_as_the_standing_kostforman_does(self) -> None:
    # Five breakfasts at 62 kr.
    assert taxable("benefit_meals", 5 * 62).taxable_by_type == {"benefit_meals": 310}
    assert taxable("benefit_meals", 5 * 62).taxable_by_type == taxable("benefit_meals", 310).taxable_by_type


class TestAOneOffOvrigForman:
  @pytest.mark.asyncio
  async def test_is_taxed_and_in_the_avgiftsunderlag_like_the_standing_ovrig_forman(self, session: AsyncSession) -> None:
    config = await load_payroll_config(session, 2026)
    from_line = calc(config, [engine_line("benefit_other", 2500)])
    from_employee = calc(config, [standing_line("benefit_other", 2500)])
    assert from_line["benefitValues"] == 2500
    assert from_line["avgifterBasis"] == 42500
    assert from_line["netSalary"] == SALARY - 9500
    for key in ("benefitValues", "taxableIncome", "avgifterBasis", "avgifterAmount", "taxWithheld", "netSalary"):
      assert from_line[key] == from_employee[key], key
