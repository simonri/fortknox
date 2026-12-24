"""Salary run -> journal entries (port of src/lib/salary/salary-entries.ts, ported early by salary.api.01).
One builder (build_salary_run_entry_lines) for the booking and the journal preview, so a rule cannot live in one and
be missing in the other; create_salary_run_entries posts exactly those lines.

Computed on the TS's doubles; each line's amounts are the öre-rounded Decimal of that double (debit_natural /
credit_natural, or from_double of a roundOre / Math.round(x*100)/100), which js_stringify writes as the TS's number.
"""

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.accounts.chart_of_accounts_service import activate_accounts
from api.accounts.ops import LedgerOperationContext
from api.bookkeeping import posting_port
from api.bookkeeping.engine import find_fiscal_period
from api.bookkeeping.line_side import credit_natural, debit_natural
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.posting_categories import category_for_template_group
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.service import AccountsNotInChartError
from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.js_json import js_number, utf16_sort_key
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key, normalize_line_dimensions
from api.dimensions.rules import apply_dimension_rules, fetch_active_dimension_rules, is_dimension_rule_exempt_source
from api.money import from_double, js_math_round, js_round2, round_ore_double, to_double
from api.salary.account_mapping import (
  SALARY_ACCOUNTS,
  SalaryAccountContext,
  is_tax_free_reimbursement_type,
  line_item_account,
  net_deduction_account,
  vacation_liability_change_account,
)
from api.salary.benefit_payments import is_benefit_item_type
from api.salary.declared_avgifter import compute_declared_avgifter_with_overrides, is_f_skatt_status, resolve_declared_avgifter_params
from api.salary.lonevaxling import calculate_lone_vaxling_pension_provision
from api.salary.regional_support import compute_regional_support, regional_support_enabled
from api.salary.rows import attempt, db_message, json_rows
from api.salary.text_rows import is_text_row
from api.salary.vacation_liability_method import run_remeasures_vacation_liability
from api.salary.vacation_liability_remeasure import link_run_remeasurement, plan_vacation_liability_remeasure, upsert_run_remeasurement

_ACCOUNT_LABELS = {
  "7010": "Löner kollektivanställda",
  "7081": "Sjuklöner kollektivanställda",
  "7082": "Semesterlöner kollektivanställda",
  "7210": "Löner tjänstemän",
  "7220": "Löner företagsledare",
  "7240": "Styrelsearvoden",
  "7281": "Sjuklöner",
  "7282": "Sjuklöner företagsledare",
  "7285": "Semesterlöner",
  "7286": "Semesterlöner företagsledare",
  "7321": "Traktamenten skattefria",
  "7322": "Traktamenten skattepliktiga",
  resolve_account_role(PINNED_JURISDICTION, "foreign_per_diem_tax_free"): "Traktamenten skattefria, utlandet",
  resolve_account_role(PINNED_JURISDICTION, "foreign_per_diem_taxable"): "Traktamenten skattepliktiga, utlandet",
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


def _account_context(emp: Mapping[str, Any]) -> SalaryAccountContext:
  return SalaryAccountContext(emp["employment_type"], emp.get("personnel_category"))


def salary_run_description(run: dict[str, Any]) -> str:
  """ "Lön YYYY-MM", the booking's and the preview's voucher description."""
  return f"Lön {run['period_year']}-{int(run['period_month']):02d}"


def salary_run_data_from_rows(run: dict[str, Any], roster: list[dict[str, Any]]) -> dict[str, Any]:
  """The stored run + roster as the engine input: the tax override replaces tax_withheld (the net moves by the same
  amount); F-skatt payees carry no avgifter override and a zero basis; the amount override is flagged so the 2731
  split mirrors the AGI's override path. The dimensions bag and the personnel category are read live from the employee
  row, so preview and booking show the same split and the same wage accounts (book_run stamps the category it read on
  the roster row before it posts)."""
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
        "personnel_category": emp.get("personnel_category"),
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
            **({"benefit_type": li["benefit_type"]} if li.get("benefit_type") else {}),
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
    "total_gross": _d(run.get("total_gross")),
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
    # Lines without an override and the base salary remainder book on the account the resolver gives this employee.
    ctx = _account_context(emp)
    dimensions = coerce_dimensions_bag(emp.get("default_dimensions"))
    line_item_total = 0.0
    for li in emp["line_items"]:
      item_type = li["item_type"]
      if is_text_row(li):
        continue  # words on the payslip, no money
      if item_type == "oresavrundning":
        add_expense(li.get("account_number") or line_item_account("oresavrundning", ctx), dimensions, li["amount"])
        continue
      if li.get("is_net_deduction"):
        account = li.get("account_number") or net_deduction_account(item_type, li.get("benefit_type"), ctx)
        net_deductions[account] = net_deductions.get(account, 0.0) + li["amount"]
        continue
      if is_tax_free_reimbursement_type(item_type):
        account = li.get("account_number") or line_item_account(item_type, ctx)
        if item_type == "expense_reimbursement":
          net_deductions[account] = net_deductions.get(account, 0.0) + li["amount"]
        else:
          add_expense(account, dimensions, li["amount"])
        continue
      if li.get("is_gross_deduction"):
        continue
      if is_benefit_item_type(item_type):
        continue  # a förmånsvärde raises tax and avgifter but is no cost or payment
      add_expense(li.get("account_number") or line_item_account(item_type, ctx), dimensions, li["amount"])
      line_item_total += li["amount"]
    # The debit side always equals gross_salary: the remainder books on the default salary account.
    base_remainder = float(js_round2(emp["gross_salary"] - line_item_total))
    if base_remainder != 0:
      add_expense(line_item_account("monthly_salary", ctx), dimensions, base_remainder)

  for bucket in expense.values():
    amount = bucket["amount"]
    # On the rounded amount: rows that cancel to float noise would otherwise post a 0,00 line.
    if round_ore_double(amount) == 0:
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


def _bucket_by_employee_dimensions(
  employees: list[dict[str, Any]], amount_of: Callable[[dict[str, Any]], Any], account_of: Callable[[dict[str, Any]], str]
) -> list[dict[str, Any]]:
  buckets: dict[str, dict[str, Any]] = {}
  for emp in employees:
    amount = amount_of(emp)
    if not amount:
      continue
    dimensions = coerce_dimensions_bag(emp.get("default_dimensions"))
    account = account_of(emp)
    key = f"{account}\u0000{dimensions_bag_key(dimensions)}"
    bucket = buckets.get(key) or {"account": account, "dimensions": dimensions, "amount": 0.0}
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
  if not _has_avgifter_basis(employees):
    return rounded_avgifter, 0.0
  declared = compute_declared_avgifter_with_overrides(_declared_rows(employees), resolve_declared_avgifter_params(run.get("calculation_params")))
  remainder = round_ore_double(rounded_avgifter - declared.total_amount)
  if remainder < 0 or remainder >= len(employees) + 2:
    return rounded_avgifter, 0.0
  return declared.total_amount, remainder


def regional_support_deduction(run: Mapping[str, Any]) -> float:
  """The regionalt stöd avdrag (FK476) the run's AGI subtracts from the avgift, from the booking's own roster rows: 0
  unless the run was calculated with the setting on, or when the roster lacks the underlag columns."""
  if not regional_support_enabled(run.get("calculation_params")):
    return 0.0
  employees = run["employees"]
  if not _has_avgifter_basis(employees):
    return 0.0
  support = compute_regional_support(_declared_rows(employees))
  return support.deduction if support is not None else 0.0


def _has_avgifter_basis(employees: list[dict[str, Any]]) -> bool:
  return all(e.get("avgifter_amount_overridden") is True or isinstance(e.get("avgifter_basis"), int | float | Decimal) for e in employees)


def _declared_rows(employees: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [
    {
      "basis": e.get("avgifter_basis") or 0.0,
      "rate": e["avgifter_rate"],
      "category": e.get("avgifter_category"),
      "overrideAmount": e["avgifter_amount"] if e.get("avgifter_amount_overridden") is True else None,
    }
    for e in employees
  ]


def _build_avgifter_lines(run: dict[str, Any], desc: str) -> list[dict[str, Any]]:
  buckets = _bucket_by_employee_dimensions(run["employees"], lambda e: e["avgifter_amount"], lambda _: SALARY_ACCOUNTS["AVGIFTER_EXPENSE"])
  if not buckets:
    return []
  rounded = _sum(buckets)
  gross_liability, utjamning = split_avgifter_liability(run, rounded)
  # The FK476 avdrag lowers both the cost and 2731, so 2731 equals the FK487 the AGI files; never more than the liability.
  regional_deduction = min(regional_support_deduction(run), max(gross_liability, 0.0))
  liability = round_ore_double(gross_liability - regional_deduction)
  label = f"{desc}: Arbetsgivaravgifter"
  lines = [
    {
      "account_number": b["account"],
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
  if regional_deduction > 0:
    lines.append(_line(SALARY_ACCOUNTS["AVGIFTER_EXPENSE"], 0, from_double(regional_deduction), f"{desc}: Avdrag regionalt stöd"))
  return lines


def _cost_and_liability(
  employees: list[dict[str, Any]], amount_of: Callable[[dict[str, Any]], Any], expense: str | Callable[[dict[str, Any]], str], liability: str, label: str
) -> list[dict[str, Any]]:
  """One debit per (cost account, dimensions) bucket, one credit for their sum. `expense` is the cost account, or the
  rule that gives each employee's."""
  buckets = _bucket_by_employee_dimensions(employees, amount_of, expense if callable(expense) else lambda _: expense)
  credit = _sum(buckets)
  lines = [
    {
      "account_number": b["account"],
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
      lambda e: vacation_liability_change_account(_account_context(e)),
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


def vacation_voucher_description(desc: str, remeasure: bool) -> str:
  """The vacation verifikat's text: the accrual, or the remeasurement under 'remeasure'."""
  return f"{desc}: Semesterlöneskuld" if remeasure else f"{desc}: Semesteravsättning"


async def plan_run_vacation_remeasure(session: AsyncSession, company_id: Any, run: Mapping[str, Any]) -> dict[str, Any]:
  """The remeasurement a run calculated under 'remeasure' books: as of its payment date, counting the run itself as
  booked. Shared by the booking and the journal preview route, so the previewed vacation verifikat is the one that posts
  on unchanged books."""
  planned = await plan_vacation_liability_remeasure(session, company_id, run["payment_date"], in_flight_run_id=run["id"])
  if not planned["ok"]:
    raise SalaryEntriesError(
      f"Ingen räkenskapsperiod täcker {run['payment_date']}, så semesterlöneskulden kan inte räknas om."
      if planned["code"] == "VALIDATION_ERROR"
      else "Semesterlöneskulden kunde inte räknas om. Försök igen."
    )
  return planned["data"]


def build_salary_run_entry_lines(
  run: dict[str, Any], desc: str, bank_account: str, vacation_remeasure_lines: list[dict[str, Any]] | None = None
) -> dict[str, list[dict[str, Any]]]:
  """The four salary vouchers' lines: salary (on `bank_account`, the company's resolved bank account), avgifter,
  vacation and pension (each empty when it has nothing to post). `vacation_remeasure_lines` are the remeasurement's
  lines under 'remeasure' (plan_run_vacation_remeasure); absent, the vacation voucher books the accrual."""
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
    "vacationLines": vacation_remeasure_lines
    if vacation_remeasure_lines is not None
    else _build_vacation_lines(posting, desc, total_vacation, total_vacation_avgifter)
    if total_vacation > 0 or total_vacation_avgifter > 0
    else [],
    "pensionLines": _build_pension_lines(posting, desc, total_slp) if total_pension > 0 else [],
  }


# ── Posting (createSalaryRunEntries) ─────────────────────────────────────────────────────────────────────────────

SALARY_SOURCE_TYPE = "salary_payment"
SALARY_RUN_PARTIALLY_BOOKED = "SALARY_RUN_PARTIALLY_BOOKED"

log = structlog.get_logger("salary-entries")


class SalaryEntriesError(Exception):
  """The TS's plain `new Error(...)` refusals: the book route answers them as SALARY_RUN_BOOK_FAILED."""


class SalaryRunPartiallyBookedError(Exception):
  """The run already has posted vouchers that are not the ones this booking would post (a duplicate from an earlier
  retry, or one posted before the run's data or the company's rules changed): reverse them, then book again."""

  code = SALARY_RUN_PARTIALLY_BOOKED

  def __init__(self, entries: list[dict[str, Any]]) -> None:
    labels = ", ".join(format_voucher(entry) for entry in entries)
    super().__init__(
      f"Lönekörningen har redan bokförda verifikationer ({labels}) från ett tidigare försök som inte stämmer med körningen. "
      + "Återför dem och bokför sedan lönekörningen igen."
    )
    self.message_en = (
      f"The salary run already has posted vouchers ({labels}) from an earlier attempt that do not match the run. Reverse them, then book the run again."
    )
    self.details = {"voucher_numbers": [format_voucher(entry) for entry in entries], "entry_ids": [entry["id"] for entry in entries]}


def salary_run_business_event(run: Mapping[str, Any], link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of a salary run (kind payroll.salary_paid): ONE event for the run's 1-4 verifikat, dated the
  payment date. A run of one employee names that employee as party (type and id only), a run of several names none. The
  amount is the run's bruttolön (salary_runs.total_gross); nothing per employee goes into the evidence. The idempotency
  key is the run's own, so a resumed booking links its vouchers to the event the first attempt recorded."""
  amount = from_double(abs(to_double(run["total_gross"])))
  employees = run["employees"]
  evidence = link_basis["link_evidence"]
  return {
    "kind": "payroll.salary_paid",
    "category": category_for_template_group("personnel"),
    "occurredOn": run["payment_date"],
    "subject": {"type": "salary_run", "id": str(run["id"])},
    "party": {"type": "employee", "id": str(employees[0]["employee_id"])} if len(employees) == 1 else None,
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": {"link_basis": link_basis["link_basis"], "link_evidence": evidence},
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": posting_port.mapping_version("salaryRun"),
    "jurisdiction": "SE",
    "idempotencyKey": f"payroll.salary_paid:salary_run:{run['id']}",
  }


async def create_salary_run_entries(session: AsyncSession, company_id: Any, user_id: Any, run: dict[str, Any]) -> dict[str, Any]:
  """The run's 1-4 vouchers (each only when it has lines: a run whose only amount is a förmånsvärde has no salary
  voucher), all with source_type 'salary_payment' and source_id = the run id, posted as one set through the posting
  port: every voucher passes the engine's checks before the first is numbered, and while POSTING_EVENTS is on every
  draft is linked to the run's one event (salary_run_business_event). Retry-safe: a posted voucher of the run that is exactly
  the one this booking would post is adopted, never posted again; one that matches nothing stops the booking with
  SalaryRunPartiallyBookedError. A run calculated under 'remeasure' books the semesterlöneskuld remeasurement instead of
  the accrual and stores the frozen calculation as its underlag. Returns {salaryEntry, avgifterEntry, vacationEntry, pensionEntry}."""
  posting_run = _resolve_lone_vaxling_pension(run)
  entry_date = run["payment_date"]
  fiscal_period_id = await find_fiscal_period(session, company_id, entry_date)
  if not fiscal_period_id:
    raise SalaryEntriesError(f"Ingen öppen räkenskapsperiod för datum {entry_date}")

  desc = salary_run_description(run)
  # The company's primary cash account, the resolver the preview calls (#3097).
  bank_account = await resolve_primary_bank_account(session, company_id, log)
  # Under 'remeasure' the vacation voucher is the remeasurement as of the payment date, the run's own posted vouchers
  # left out of the starting balance, so a resumed booking computes the same.
  remeasure = await plan_run_vacation_remeasure(session, company_id, run) if run_remeasures_vacation_liability(run.get("calculation_params")) else None

  # The line sets come from the builder the preview renders, so what the user approved on screen is what posts.
  built = build_salary_run_entry_lines(posting_run, desc, bank_account, remeasure["lines"] if remeasure is not None else None)
  await _activate_salary_accounts(session, company_id, user_id, built)

  vouchers: list[dict[str, Any]] = []
  if built["salaryLines"]:
    vouchers.append({"slot": "salary", "description": desc, "lines": built["salaryLines"]})
  if built["avgifterLines"]:
    vouchers.append({"slot": "avgifter", "description": f"{desc}: Arbetsgivaravgifter", "lines": built["avgifterLines"]})
  if built["vacationLines"]:
    vouchers.append({"slot": "vacation", "description": vacation_voucher_description(desc, remeasure is not None), "lines": built["vacationLines"]})
  if built["pensionLines"]:
    vouchers.append({"slot": "pension", "description": f"{desc}: Pensionsavsättning", "lines": built["pensionLines"]})
  # A nollkörning is booked without coming here, so no voucher means the run's totals and its rows disagree.
  if not vouchers:
    raise SalaryEntriesError("Lönekörningen har belopp men inga rader att bokföra. Beräkna om körningen och försök igen.")

  adopted = await _adopt_posted_run_vouchers(session, company_id, run["id"], entry_date, vouchers)
  pending = [v for v in vouchers if v["slot"] not in adopted]
  # The remeasurement's underlag exists before its verifikat does.
  if remeasure is not None:
    await upsert_run_remeasurement(session, company_id=company_id, salary_run_id=run["id"], plan=remeasure)
  inputs = []
  for voucher in pending:
    log.info(f'Creating salary run entry "{voucher["description"]}": {len(voucher["lines"])} lines')
    inputs.append(
      {
        "fiscal_period_id": fiscal_period_id,
        "entry_date": entry_date,
        "description": voucher["description"],
        "source_type": SALARY_SOURCE_TYPE,
        "source_id": run["id"],
        "voucher_series": run.get("voucher_series"),
        "lines": voucher["lines"],
      }
    )
  created = await posting_port.post_journal_entry_set(
    session, company_id, user_id, event=lambda: salary_run_business_event(run, posting_port.link_basis_columns("user_created")), inputs=inputs
  )

  by_slot = dict(adopted)
  for index, voucher in enumerate(pending):
    by_slot[voucher["slot"]] = created[index]
  vacation_entry = by_slot.get("vacation")
  if remeasure is not None and vacation_entry is not None:
    link_error = await link_run_remeasurement(session, company_id=company_id, salary_run_id=run["id"], journal_entry_id=vacation_entry["id"])
    if link_error is not None:
      log.warning(
        "semesterlöneskuld remeasurement stored but not linked to its verifikat",
        salaryRunId=str(run["id"]),
        journalEntryId=str(vacation_entry["id"]),
        message=link_error,
      )
  return {
    "salaryEntry": by_slot.get("salary"),
    "avgifterEntry": by_slot.get("avgifter"),
    "vacationEntry": vacation_entry,
    "pensionEntry": by_slot.get("pension"),
  }


async def _adopt_posted_run_vouchers(
  session: AsyncSession, company_id: Any, run_id: str, entry_date: str, vouchers: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
  """The run's posted vouchers (source_type salary_payment, source_id the run, status posted: a reversed voucher is
  'reversed' and its storno is source_type 'storno'), each adopted for the slot whose voucher it IS (same entry date
  and the same lines after the company's default/fixed dimension rules). Fails closed on a failed lookup."""
  found = await attempt(
    session,
    """
      SELECT to_jsonb(je) || jsonb_build_object('lines', coalesce((
        SELECT jsonb_agg(jsonb_build_object('account_number', l.account_number, 'debit_amount', l.debit_amount,
                                            'credit_amount', l.credit_amount, 'dimensions', l.dimensions) ORDER BY l.ctid)
        FROM journal_entry_lines l WHERE l.journal_entry_id = je.id), '[]'::jsonb)) AS row
      FROM journal_entries je
      WHERE je.company_id = :c AND je.source_type = :t AND je.source_id = CAST(CAST(:r AS text) AS uuid) AND je.status = 'posted'
      ORDER BY je.voucher_number
    """,
    {"c": company_id, "t": SALARY_SOURCE_TYPE, "r": str(run_id)},
  )
  if found.error is not None:
    raise SalaryEntriesError(f"Kunde inte kontrollera lönekörningens tidigare bokförda verifikationer: {db_message(found.error)}")
  posted = [r["row"] for r in json_rows(found)]
  adopted: dict[str, dict[str, Any]] = {}
  if not posted:
    return adopted

  rules = [] if is_dimension_rule_exempt_source(SALARY_SOURCE_TYPE) else await fetch_active_dimension_rules(session, company_id)
  if rules is None:
    # Without the rules a match cannot be proven, and a mismatch would tell the user to reverse vouchers that may be
    # right. Stop; a retry decides.
    raise SalaryEntriesError("Kunde inte läsa företagets dimensionsregler. Försök igen.")
  wanted = [{"slot": v["slot"], "fingerprint": _lines_fingerprint(apply_dimension_rules(v["lines"], rules))} for v in vouchers]

  strays: list[dict[str, Any]] = []
  for entry in posted:
    fingerprint = _lines_fingerprint(entry.get("lines") or [])
    match = None
    if entry.get("entry_date") == entry_date:
      match = next((w for w in wanted if w["slot"] not in adopted and w["fingerprint"] == fingerprint), None)
    if match:
      adopted[match["slot"]] = entry
    else:
      strays.append(entry)
  if strays:
    raise SalaryRunPartiallyBookedError(strays)
  log.warning(
    "resuming an interrupted salary booking: already-posted vouchers are adopted, not posted again",
    companyId=str(company_id),
    salaryRunId=str(run_id),
    adopted=[{"slot": slot, "entryId": entry["id"]} for slot, entry in adopted.items()],
  )
  return adopted


def _ore_cents(value: Any) -> float:
  """Math.round(Number(x || 0) * 100)."""
  return js_math_round(to_double(value or 0) * 100)


def _lines_fingerprint(lines: list[Any]) -> str:
  """Order-independent identity of a voucher's lines: account, debit and credit in öre, and the normalized
  dimensions bag. Descriptions are left out: an inline rättelse may reword them without changing what was booked."""
  parts = [
    "\u0000".join(
      [
        line["account_number"],
        js_number(_ore_cents(line.get("debit_amount"))),
        js_number(_ore_cents(line.get("credit_amount"))),
        dimensions_bag_key(normalize_line_dimensions(line)),
      ]
    )
    for line in lines
  ]
  return "\u0001".join(sorted(parts, key=utf16_sort_key))


async def _activate_salary_accounts(session: AsyncSession, company_id: Any, user_id: Any, built: dict[str, list[dict[str, Any]]]) -> None:
  """Every account the built lines post to, usable before the engine resolves it: missing BAS accounts are created and
  deactivated ones reactivated through activate_accounts. A number neither in the chart nor in BAS 2026 is refused."""
  needed = list(dict.fromkeys(line["account_number"] for lines in built.values() for line in lines))
  outcome = await activate_accounts(
    LedgerOperationContext(session=session, company_id=UUID(str(company_id)), log=log, user_id=UUID(str(user_id))),
    needed,
  )
  if not outcome.ok:
    raise SalaryEntriesError(f"Kunde inte aktivera lönekontona ({outcome.code})")
  data = outcome.data
  if data["unknown"]:
    raise AccountsNotInChartError(data["unknown"])
  if data["activated"] + data["reactivated"] > 0:
    numbers = ", ".join(account["account_number"] for account in data["accounts"])
    log.info(f"Activated {data['activated']} and reactivated {data['reactivated']} salary accounts: {numbers}")
