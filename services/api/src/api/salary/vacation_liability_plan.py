"""The verifikat of a semesterlöneskuld remeasurement, from a valuation, the booked specification per employee and the
booked balances (port of src/lib/salary/vacation-liability-plan.ts, ported early by salary.delta.11). Pure:
vacation_liability_remeasure reads the inputs, ranks the dimension bags (dimension_bag_order) and posts. Computed on the TS's doubles; the lines carry Decimals."""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from api.bookkeeping.line_side import LineSides, credit_natural, debit_natural
from api.dimensions.resolver import LineDimensions, coerce_dimensions_bag, dimensions_bag_key
from api.money import round_ore_double, sum_ore, to_double
from api.salary.account_mapping import SALARY_ACCOUNTS, SalaryAccountContext, VacationLiabilityChangeAccount, vacation_liability_change_account
from api.salary.vacation_liability_days import VacationLiabilityDays

if TYPE_CHECKING:
  from api.salary.vacation_liability_valuation import VacationLiabilityEmployeeValue, VacationLiabilityValuation

# Book an adjustment only beyond this (öre noise is no verifikat); the semesterårsavslut uses the same.
DRIFT_TOLERANCE_SEK = 1

# Where a change books for nobody in particular: the tjänsteman account, as split_vacation_liability_change falls back.
_DEFAULT_CHANGE_ACCOUNT = vacation_liability_change_account(SalaryAccountContext("employee", None))

# Line texts: the user's words on the verifikat (stored data stays Swedish).
REMEASURE_LINE_TEXT = "Semesterlöneskuld, förändring"
REMEASURE_AVGIFTER_LINE_TEXT = "Sociala avgifter på semesterlöneskuld, förändring"


class BookedVacationSpecRow(TypedDict):
  """One employee's share of what 2920/2940 hold (the Semesterskuld report's booked specification)."""

  employee_id: str
  employee_name: str
  accrued_amount: float
  accrued_avgifter: float
  liability_change_account: VacationLiabilityChangeAccount


class RemeasurePlanRow(TypedDict):
  """booked_*: the employee's share of 2920/2940 before the remeasurement. adjustment_*: what the verifikat moves for
  this employee (difference plus share of the unexplained rest)."""

  employee_id: str
  employee_name: str
  account: VacationLiabilityChangeAccount
  dimensions: LineDimensions | None
  days: VacationLiabilityDays | None
  day_value_sek: float
  variable_vacation_pay_sek: float
  avgifter_rate: float
  computed_liability_sek: float
  computed_avgifter_sek: float
  booked_liability_sek: float
  booked_avgifter_sek: float
  adjustment_2920: float
  adjustment_2940: float


class RemeasureLine(LineSides):
  account_number: str
  line_description: str
  dimensions: NotRequired[LineDimensions]


class RemeasurePlan(TypedDict):
  """booked_*: 2920/2940 as booked on the date (a run's own vouchers left out). difference_*: computed minus booked, what
  the remeasurement moves. lines is empty when nothing beyond 1 krona would move."""

  as_of_date: str
  basis: str
  day_value_policy: str
  settlement_year: int
  booked_2920: float
  booked_2940: float
  computed_liability: float
  computed_avgifter: float
  difference_2920: float
  difference_2940: float
  rows: list[RemeasurePlanRow]
  lines: list[RemeasureLine]


def _sum(values: Sequence[float]) -> float:
  return to_double(sum_ore(values))


def _allocate(total: float, weights: Sequence[float]) -> list[float]:
  """Split `total` over `weights`, each part rounded to öre and the largest weight absorbing the rounding, so the parts
  sum to `total` exactly. Without a positive weight it splits evenly."""
  if not weights or round_ore_double(total) == 0:
    return [0] * len(weights)
  base = [max(0, w) for w in weights]
  if not any(base):
    base = [1] * len(weights)
  weight_sum: float = 0
  for w in base:
    weight_sum += w
  parts = [round_ore_double((total * w) / weight_sum) for w in base]
  largest = base.index(max(base))
  parts[largest] = round_ore_double(parts[largest] + total - _sum(parts))
  return parts


def build_remeasure_plan(
  valuation: "VacationLiabilityValuation",
  spec: Sequence[BookedVacationSpecRow],
  *,
  booked_2920: float,
  booked_2940: float,
  bag_order: Callable[[str], int],
) -> RemeasurePlan:
  """The plan from a valuation, the booked specification per employee and the booked balances. Pure. bag_order ranks a
  dimensions_bag_key as localeCompare does (vacation_liability_remeasure.dimension_bag_order)."""
  value_by_id: dict[str, VacationLiabilityEmployeeValue] = {row["employee_id"]: row for row in valuation["rows"]}
  spec_by_id = {row["employee_id"]: row for row in spec}
  ids = list(dict.fromkeys([*(r["employee_id"] for r in valuation["rows"]), *(r["employee_id"] for r in spec)]))

  def computed_of(employee_id: str) -> tuple[float, float]:
    value = value_by_id.get(employee_id)
    return (value["computed_liability_sek"], value["computed_avgifter_sek"]) if value else (0, 0)

  def booked_of(employee_id: str) -> tuple[float, float]:
    own = spec_by_id.get(employee_id)
    return (round_ore_double(own["accrued_amount"]), round_ore_double(own["accrued_avgifter"])) if own else (0, 0)

  computed = [computed_of(i) for i in ids]
  booked = [booked_of(i) for i in ids]

  def side(n: int, booked_balance: float) -> tuple[float, float, list[float]]:
    """The computed total of one side, its difference to the ledger, and each employee's adjustment: the own difference
    plus a share of what the ledger holds beyond (or short of) the employees' shares."""
    total = _sum([c[n] for c in computed])
    difference = round_ore_double(total - booked_balance)
    rest = round_ore_double(difference - _sum([round_ore_double(c[n] - b[n]) for c, b in zip(computed, booked, strict=True)]))
    parts = _allocate(rest, [c[n] for c in computed])
    return total, difference, [round_ore_double(c[n] - b[n] + part) for c, b, part in zip(computed, booked, parts, strict=True)]

  computed_liability, difference_2920, adjustments_2920 = side(0, booked_2920)
  computed_avgifter, difference_2940, adjustments_2940 = side(1, booked_2940)

  rows: list[RemeasurePlanRow] = []
  for n, employee_id in enumerate(ids):
    value, own = value_by_id.get(employee_id), spec_by_id.get(employee_id)
    rows.append(
      {
        "employee_id": employee_id,
        "employee_name": value["employee_name"] if value else own["employee_name"] if own else "",
        "account": value["liability_change_account"] if value else own["liability_change_account"] if own else _DEFAULT_CHANGE_ACCOUNT,
        "dimensions": coerce_dimensions_bag(value["default_dimensions"]) if value else None,
        "days": value["days"] if value else None,
        "day_value_sek": value["day_value_sek"] if value else 0,
        "variable_vacation_pay_sek": value["variable_vacation_pay_sek"] if value else 0,
        "avgifter_rate": value["avgifter_rate"] if value else 0,
        "computed_liability_sek": computed[n][0],
        "computed_avgifter_sek": computed[n][1],
        "booked_liability_sek": booked[n][0],
        "booked_avgifter_sek": booked[n][1],
        "adjustment_2920": adjustments_2920[n],
        "adjustment_2940": adjustments_2940[n],
      }
    )

  return {
    "as_of_date": valuation["as_of_date"],
    "basis": valuation["basis"],
    "day_value_policy": valuation["day_value_policy"],
    "settlement_year": valuation["settlement_year"],
    "booked_2920": round_ore_double(booked_2920),
    "booked_2940": round_ore_double(booked_2940),
    "computed_liability": computed_liability,
    "computed_avgifter": computed_avgifter,
    "difference_2920": difference_2920,
    "difference_2940": difference_2940,
    "rows": rows,
    "lines": [
      *_side_lines(
        rows,
        amount_of=lambda r: r["adjustment_2920"],
        account_of=lambda r: r["account"],
        liability_account=SALARY_ACCOUNTS["VACATION_ACCRUAL_LIABILITY"],
        text=REMEASURE_LINE_TEXT,
        # No employee to carry a rest (a liability with nobody behind it): it books on 7290 without dimensions.
        orphan=0 if rows else difference_2920,
        orphan_account=_DEFAULT_CHANGE_ACCOUNT,
        bag_order=bag_order,
      ),
      *_side_lines(
        rows,
        amount_of=lambda r: r["adjustment_2940"],
        account_of=lambda r: SALARY_ACCOUNTS["VACATION_AVGIFTER_EXPENSE"],
        liability_account=SALARY_ACCOUNTS["VACATION_AVGIFTER_LIABILITY"],
        text=REMEASURE_AVGIFTER_LINE_TEXT,
        orphan=0 if rows else difference_2940,
        orphan_account=SALARY_ACCOUNTS["VACATION_AVGIFTER_EXPENSE"],
        bag_order=bag_order,
      ),
    ],
  }


def _side_lines(
  rows: Sequence[RemeasurePlanRow],
  *,
  amount_of: Callable[[RemeasurePlanRow], float],
  account_of: Callable[[RemeasurePlanRow], str],
  liability_account: str,
  text: str,
  orphan: float,
  orphan_account: str,
  bag_order: Callable[[str], int],
) -> list[RemeasureLine]:
  """One side of the verifikat: cost buckets per account and dimensions bag, the liability as one line."""
  buckets: dict[tuple[str, str], dict[str, Any]] = {}
  for row in rows:
    amount = amount_of(row)
    if not amount:
      continue
    account, dimensions = account_of(row), row["dimensions"]
    bucket = buckets.setdefault((account, dimensions_bag_key(dimensions)), {"dimensions": dimensions, "amount": 0})
    bucket["amount"] = round_ore_double(bucket["amount"] + amount)
  if round_ore_double(orphan) != 0:
    buckets[(orphan_account, "")] = {"dimensions": None, "amount": round_ore_double(orphan)}
  costs = sorted((item for item in buckets.items() if item[1]["amount"] != 0), key=lambda item: (item[0][0], bag_order(item[0][1])))
  total = _sum([bucket["amount"] for _, bucket in costs])
  if abs(total) <= DRIFT_TOLERANCE_SEK and all(abs(bucket["amount"]) <= DRIFT_TOLERANCE_SEK for _, bucket in costs):
    return []
  lines: list[RemeasureLine] = [
    {
      "account_number": account,
      **debit_natural(bucket["amount"]),
      "line_description": text,
      **({"dimensions": bucket["dimensions"]} if bucket["dimensions"] else {}),
    }
    for (account, _), bucket in costs
  ]
  if total != 0:
    lines.append({"account_number": liability_account, **credit_natural(total), "line_description": text})
  return lines
