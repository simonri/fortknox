"""The order of a semesterlöneskuld remeasurement's cost lines: the TS sorts them with localeCompare on the account and
the dimensions bag (src/lib/salary/vacation-liability-plan.ts, sideLines). The expected orders are Node's."""

import pytest
from api.money import to_double
from api.salary.vacation_liability_plan import build_remeasure_plan
from api.salary.vacation_liability_remeasure import dimension_bag_order
from api.salary.vacation_liability_valuation import VacationLiabilityEmployeeValue, VacationLiabilityValuation
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def _employee(n: int, code: str | None) -> VacationLiabilityEmployeeValue:
  liability = 1000 * (n + 1)
  return {
    "employee_id": f"e{n}",
    "employee_name": f"Employee {n}",
    "vacation_rule": "sammaloneregeln",
    "liability_change_account": "7290",
    "default_dimensions": {"1": code} if code else None,
    "days": {"current_year_days": 1, "saved_days": 0, "earning_days": 0, "unclosed_year_days": 0, "total_days": 1},
    "day_value_sek": liability,
    "valued_days": 1,
    "earning_sek": 0,
    "day_value_basis": "current_pay",
    "variable_vacation_pay_sek": 0,
    "computed_liability_sek": liability,
    "avgifter_rate": 0.5,
    "computed_avgifter_sek": liability / 2,
  }


class TestRemeasureLineOrder:
  @pytest.mark.parametrize(
    ("codes", "expected"),
    [
      (["KS", "KS-1"], ["KS-1", "KS"]),
      (["Butik", "adm"], ["adm", "Butik"]),
      (["200", "100"], ["100", "200"]),
      (["Z1", "Ö1", "KS", None, "Å1"], [None, "Å1", "KS", "Ö1", "Z1"]),
    ],
  )
  async def test_cost_lines_sort_as_locale_compare(self, session: AsyncSession, codes: list[str | None], expected: list[str | None]) -> None:
    rows = [_employee(n, code) for n, code in enumerate(codes)]
    total = sum(row["computed_liability_sek"] for row in rows)
    valuation: VacationLiabilityValuation = {
      "as_of_date": "2026-12-31",
      "basis": "calendar",
      "vacation_year_start": "2026-01-01",
      "day_value_policy": "daily_divisor",
      "settlement_year": 2027,
      "rows": rows,
      "totals": {"computed_liability": total, "computed_avgifter": total / 2},
    }

    plan = build_remeasure_plan(valuation, [], booked_2920=0, booked_2940=0, bag_order=await dimension_bag_order(session, valuation))

    amounts = {code: 1000 * (n + 1) for n, code in enumerate(codes)}
    assert [
      (li["account_number"], li.get("dimensions", {}).get("1"), to_double(li["debit_amount"] - li["credit_amount"])) for li in plan["lines"]
    ] == [
      *(("7290", code, amounts[code]) for code in expected),
      ("2920", None, -total),
      *(("7519", code, amounts[code] / 2) for code in expected),
      ("2940", None, -total / 2),
    ]
