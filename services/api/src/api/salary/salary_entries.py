"""Salary run -> journal lines (port of the pure part of src/lib/salary/salary-entries.ts, ported early by
salary.api.01: salaryRunDataFromRows, salaryRunDescription, buildSalaryRunEntryLines, splitAvgifterLiability).
One builder for the booking and the journal preview, so a rule cannot live in one and be missing in the other.
createSalaryRunEntries (the posting, with its resume and dimension rules) lands with the book route.

Computed on the TS's doubles; each line's amounts are the öre-rounded Decimal of that double (debit_natural /
credit_natural, or from_double of a roundOre / Math.round(x*100)/100), which js_stringify writes as the TS's number.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.line_side import credit_natural, debit_natural
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key
from api.money import from_double, js_round2, round_ore_double, to_double
from api.salary.account_mapping import SALARY_ACCOUNTS, get_line_item_account, is_tax_free_reimbursement_type
from api.salary.declared_avgifter import compute_declared_avgifter_with_overrides, is_f_skatt_status, resolve_declared_avgifter_params
from api.salary.lonevaxling import calculate_lone_vaxling_pension_provision

BENEFIT_TYPES = ("benefit_car", "benefit_housing", "benefit_meals", "benefit_wellness", "benefit_bike", "benefit_other")

_ACCOUNT_LABELS = {
  "7210": "Löner tjänstemän",
  "7220": "Löner företagsledare",
  "7240": "Styrelsearvoden",
  "7281": "Sjuklöner",
  "7285": "Semesterlöner",
  "7321": "Traktamenten skattefria",
  "7322": "Traktamenten skattepliktiga",
  "7331": "Bilersättningar skattefria",
  "7332": "Bilersättningar skattepliktiga",
  "7385": "Kostnader för fri bil",
  "2820": "Kortfristiga skulder till anställda",
  "1613": "Övriga förskott",
  "2794": "Fackföreningsavgifter",
  "2799": "Övriga löneavdrag",
  "3740": "Öres- och kronutjämning",
}


class MissingSlpRateError(ValueError):
  pass


def _d(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def account_label(account: str) -> str:
  return _ACCOUNT_LABELS.get(account, f"Konto {account}")


def get_employee_salary_account(employment_type: str) -> str:
  if employment_type == "company_owner":
    return SALARY_ACCOUNTS["SALARY_OWNER"]
  if employment_type == "board_member":
    return SALARY_ACCOUNTS["SALARY_BOARD"]
  return SALARY_ACCOUNTS["SALARY_EMPLOYEE"]


def salary_run_description(run: dict[str, Any]) -> str:
  """ "Lön YYYY-MM", the booking's and the preview's voucher description."""
  return f"Lön {run['period_year']}-{int(run['period_month']):02d}"


def salary_run_data_from_rows(run: dict[str, Any], roster: list[dict[str, Any]]) -> dict[str, Any]:
  """The stored run + roster as the engine input: the tax override replaces tax_withheld (the net moves by the same
  amount); F-skatt payees carry no avgifter override and a zero basis; the amount override is flagged so the 2731
  split mirrors the AGI's override path."""
  employees = []
  for sre in roster:
    emp = sre.get("employee") or {}
    f_skatt = is_f_skatt_status(emp.get("f_skatt_status"))
    tax = _d(sre.get("tax_withheld"))
    tax_withheld = _d(sre["tax_withheld_override"]) if sre.get("tax_withheld_override") is not None else tax
    avgifter_override = sre.get("avgifter_amount_override")
    employees.append(
      {
        "employee_id": sre["employee_id"],
        "employment_type": emp.get("employment_type") or "employee",
        "gross_salary": _d(sre.get("gross_salary")),
        "tax_withheld": tax_withheld,
        "net_salary": _d(sre.get("net_salary")) + (tax - tax_withheld),
        "avgifter_amount": _d(sre.get("avgifter_amount")) if f_skatt or avgifter_override is None else _d(avgifter_override),
        "avgifter_rate": _d(sre.get("avgifter_rate")),
        "avgifter_basis": 0.0 if f_skatt else (_d(sre["avgifter_basis"]) if sre.get("avgifter_basis") is not None else None),
        "avgifter_category": sre.get("avgifter_category"),
        "avgifter_amount_overridden": not f_skatt and avgifter_override is not None,
        "vacation_accrual": _d(sre.get("vacation_accrual")),
        "vacation_accrual_avgifter": _d(sre.get("vacation_accrual_avgifter")),
        "default_dimensions": emp.get("default_dimensions"),
        "line_items": [
          {
            "item_type": li.get("item_type"),
            "amount": _d(li.get("amount")),
            "account_number": li.get("account_number"),
            "is_net_deduction": li.get("is_net_deduction"),
            "is_gross_deduction": li.get("is_gross_deduction"),
          }
          for li in sre.get("line_items") or []
        ],
      }
    )
  return {
    "id": run["id"],
    "period_year": run["period_year"],
    "period_month": run["period_month"],
    "payment_date": run["payment_date"],
    "voucher_series": run.get("voucher_series"),
    # The payroll-rate snapshot approved with the run, never the current config.
    "calculation_params": run.get("calculation_params"),
    "employees": employees,
  }


def _resolve_lone_vaxling_pension(run: dict[str, Any]) -> dict[str, Any]:
  params = run.get("calculation_params") or {}
  slp_rate = params.get("slpRate") if isinstance(params, dict) else None
  employees = []
  for emp in run["employees"]:
    if "pension_contribution" in emp or "pension_slp" in emp:
      employees.append(emp)
      continue
    reduction = 0.0
    for li in emp["line_items"]:
      if li["item_type"] == "gross_deduction_pension":
        reduction += li["amount"]
    if round_ore_double(abs(reduction)) == 0:
      employees.append(emp)
      continue
    if not isinstance(slp_rate, int | float | Decimal) or isinstance(slp_rate, bool):
      raise MissingSlpRateError("Salary run calculation snapshot is missing the SLP rate")
    provision = calculate_lone_vaxling_pension_provision(reduction, to_double(slp_rate))
    employees.append({**emp, "pension_contribution": provision.pension_contribution, "pension_slp": provision.slp_on_pension})
  return {**run, "employees": employees}


def _line(account: str, debit: Any, credit: Any, description: str, dimensions: Any = None) -> dict[str, Any]:
  out: dict[str, Any] = {"account_number": account, "debit_amount": debit, "credit_amount": credit, "line_description": description}
  if dimensions is not None:
    out["dimensions"] = dimensions
  return out


def _ore(x: float) -> Any:
  return from_double(round_ore_double(x))


def _build_salary_lines(run: dict[str, Any], desc: str, bank_account: str) -> list[dict[str, Any]]:
  lines: list[dict[str, Any]] = []
  # (account, dimensions) buckets: two employees on one account with different bags book separate lines.
  expense: dict[str, dict[str, Any]] = {}

  def add_expense(account: str, dimensions: Any, amount: float) -> None:
    key = f"{account}\u0000{dimensions_bag_key(dimensions)}"
    bucket = expense.get(key) or {"account": account, "dimensions": dimensions, "amount": 0.0}
    bucket["amount"] += amount
    expense[key] = bucket

  # Net deductions and the 2820 relief of repaid utlägg book on their settlement accounts, aggregated.
  net_deductions: dict[str, float] = {}

  for emp in run["employees"]:
    salary_account = get_employee_salary_account(emp["employment_type"])
    dimensions = coerce_dimensions_bag(emp.get("default_dimensions"))
    line_item_total = 0.0
    for li in emp["line_items"]:
      item_type = li["item_type"]
      if item_type == "oresavrundning":
        add_expense(li.get("account_number") or get_line_item_account("oresavrundning", emp["employment_type"]), dimensions, li["amount"])
        continue
      if li.get("is_net_deduction"):
        account = li.get("account_number") or get_line_item_account(item_type, emp["employment_type"])
        net_deductions[account] = net_deductions.get(account, 0.0) + li["amount"]
        continue
      if is_tax_free_reimbursement_type(item_type):
        account = li.get("account_number") or get_line_item_account(item_type, emp["employment_type"])
        if item_type == "expense_reimbursement":
          net_deductions[account] = net_deductions.get(account, 0.0) + li["amount"]
        else:
          add_expense(account, dimensions, li["amount"])
        continue
      if li.get("is_gross_deduction"):
        continue
      if item_type in BENEFIT_TYPES:
        continue  # förmånsvärden have no cash flow
      add_expense(li.get("account_number") or get_line_item_account(item_type, emp["employment_type"]), dimensions, li["amount"])
      line_item_total += li["amount"]
    # The debit side always equals gross_salary: the remainder books on the default salary account.
    base_remainder = float(js_round2(emp["gross_salary"] - line_item_total))
    if base_remainder != 0:
      add_expense(salary_account, dimensions, base_remainder)

  for bucket in expense.values():
    amount = bucket["amount"]
    if amount == 0:
      continue
    label = f"{desc}: {account_label(bucket['account'])}"
    if amount > 0:
      lines.append(_line(bucket["account"], _ore(amount), 0, label, bucket["dimensions"]))
    else:
      lines.append(_line(bucket["account"], 0, _ore(abs(amount)), label, bucket["dimensions"]))

  for account, amount in net_deductions.items():
    rounded = round_ore_double(abs(amount))
    if rounded == 0:
      continue
    lines.append(_line(account, from_double(rounded) if amount > 0 else 0, from_double(rounded) if amount < 0 else 0, f"{desc}: {account_label(account)}"))

  total_tax = 0.0
  for e in run["employees"]:
    total_tax += e["tax_withheld"]
  if total_tax > 0:
    lines.append(_line(SALARY_ACCOUNTS["TAX_WITHHELD"], 0, js_round2(total_tax), f"{desc}: Personalskatt"))
  total_net = 0.0
  for e in run["employees"]:
    total_net += e["net_salary"]
  if total_net > 0:
    lines.append(_line(bank_account, 0, js_round2(total_net), f"{desc}: Nettolön"))
  return lines


def _bucket_by_employee_dimensions(employees: list[dict[str, Any]], amount_of: Any) -> list[dict[str, Any]]:
  buckets: dict[str, dict[str, Any]] = {}
  for emp in employees:
    amount = amount_of(emp)
    if not amount:
      continue
    dimensions = coerce_dimensions_bag(emp.get("default_dimensions"))
    key = dimensions_bag_key(dimensions)
    bucket = buckets.get(key) or {"dimensions": dimensions, "amount": 0.0}
    bucket["amount"] += amount
    buckets[key] = bucket
  out = [{**b, "amount": round_ore_double(b["amount"])} for b in buckets.values()]
  return [b for b in out if b["amount"] != 0]


def _sum(buckets: list[dict[str, Any]]) -> float:
  total = 0.0
  for b in buckets:
    total += b["amount"]
  return round_ore_double(total)


def split_avgifter_liability(run: dict[str, Any], rounded_avgifter: float) -> tuple[float, float]:
  """(liability, utjämning): the whole-krona declared amount on 2731 and the remainder on 3740, or the öre-exact
  liability when the remainder falls outside [0, employees + 2) (stored amounts diverge from their underlag)."""
  if rounded_avgifter <= 0:
    return rounded_avgifter, 0.0
  employees = run["employees"]
  if not all(e.get("avgifter_amount_overridden") is True or isinstance(e.get("avgifter_basis"), int | float) for e in employees):
    return rounded_avgifter, 0.0
  declared = compute_declared_avgifter_with_overrides(
    [
      {
        "basis": e.get("avgifter_basis") or 0.0,
        "rate": e["avgifter_rate"],
        "category": e.get("avgifter_category"),
        "overrideAmount": e["avgifter_amount"] if e.get("avgifter_amount_overridden") is True else None,
      }
      for e in employees
    ],
    resolve_declared_avgifter_params(run.get("calculation_params")),
  )
  remainder = round_ore_double(rounded_avgifter - declared.total_amount)
  if remainder < 0 or remainder >= len(employees) + 2:
    return rounded_avgifter, 0.0
  return declared.total_amount, remainder


def _build_avgifter_lines(run: dict[str, Any], desc: str) -> list[dict[str, Any]]:
  buckets = _bucket_by_employee_dimensions(run["employees"], lambda e: e["avgifter_amount"])
  if not buckets:
    return []
  rounded = _sum(buckets)
  liability, utjamning = split_avgifter_liability(run, rounded)
  label = f"{desc}: Arbetsgivaravgifter"
  lines = [
    {
      "account_number": SALARY_ACCOUNTS["AVGIFTER_EXPENSE"],
      **debit_natural(b["amount"]),
      "line_description": label,
      **({"dimensions": b["dimensions"]} if b["dimensions"] is not None else {}),
    }
    for b in buckets
  ]
  if liability != 0:
    lines.append({"account_number": SALARY_ACCOUNTS["AVGIFTER_LIABILITY"], **credit_natural(liability), "line_description": label})
  if utjamning > 0:
    lines.append(_line(SALARY_ACCOUNTS["ORESUTJAMNING"], 0, from_double(utjamning), f"{desc}: Öres- och kronutjämning"))
  return lines


def _cost_and_liability(employees: list[dict[str, Any]], amount_of: Any, expense: str, liability: str, label: str) -> list[dict[str, Any]]:
  buckets = _bucket_by_employee_dimensions(employees, amount_of)
  credit = _sum(buckets)
  lines = [
    {
      "account_number": expense,
      **debit_natural(b["amount"]),
      "line_description": label,
      **({"dimensions": b["dimensions"]} if b["dimensions"] is not None else {}),
    }
    for b in buckets
  ]
  lines.append({"account_number": liability, **credit_natural(credit), "line_description": label})
  return lines


def _build_vacation_lines(run: dict[str, Any], desc: str, total_vacation: float, total_avgifter: float) -> list[dict[str, Any]]:
  lines: list[dict[str, Any]] = []
  if float(js_round2(total_vacation)) > 0:
    lines += _cost_and_liability(
      run["employees"],
      lambda e: e["vacation_accrual"],
      SALARY_ACCOUNTS["VACATION_ACCRUAL_EXPENSE"],
      SALARY_ACCOUNTS["VACATION_ACCRUAL_LIABILITY"],
      f"{desc}: Semesteravsättning",
    )
  if float(js_round2(total_avgifter)) > 0:
    lines += _cost_and_liability(
      run["employees"],
      lambda e: e["vacation_accrual_avgifter"],
      SALARY_ACCOUNTS["VACATION_AVGIFTER_EXPENSE"],
      SALARY_ACCOUNTS["VACATION_AVGIFTER_LIABILITY"],
      f"{desc}: Sociala avgifter på semester",
    )
  return lines


def _build_pension_lines(run: dict[str, Any], desc: str, total_slp: float) -> list[dict[str, Any]]:
  lines = _cost_and_liability(
    run["employees"],
    lambda e: e.get("pension_contribution") or 0,
    SALARY_ACCOUNTS["PENSION_EXPENSE"],
    SALARY_ACCOUNTS["PENSION_LIABILITY"],
    f"{desc}: Pensionsförsäkringspremier",
  )
  if float(js_round2(total_slp)) > 0:
    lines += _cost_and_liability(
      run["employees"],
      lambda e: e.get("pension_slp") or 0,
      SALARY_ACCOUNTS["SLP_EXPENSE"],
      SALARY_ACCOUNTS["SLP_LIABILITY"],
      f"{desc}: Särskild löneskatt 24,26%",
    )
  return lines


def build_salary_run_entry_lines(run: dict[str, Any], desc: str, bank_account: str) -> dict[str, list[dict[str, Any]]]:
  """The four salary vouchers' lines: salary (on `bank_account`, the company's resolved bank account), avgifter,
  vacation and pension (each empty when it has nothing to post)."""
  posting = _resolve_lone_vaxling_pension(run)
  employees = posting["employees"]

  def total(key: str) -> float:
    s = 0.0
    for e in employees:
      s += e.get(key) or 0
    return s

  total_vacation = total("vacation_accrual")
  total_vacation_avgifter = total("vacation_accrual_avgifter")
  total_pension = total("pension_contribution")
  total_slp = total("pension_slp")
  return {
    "salaryLines": _build_salary_lines(posting, desc, bank_account),
    "avgifterLines": _build_avgifter_lines(posting, desc),
    "vacationLines": _build_vacation_lines(posting, desc, total_vacation, total_vacation_avgifter) if total_vacation > 0 or total_vacation_avgifter > 0 else [],
    "pensionLines": _build_pension_lines(posting, desc, total_slp) if total_pension > 0 else [],
  }
