"""Salary run -> journal entries (port of src/lib/salary/salary-entries.ts, ported early by salary.api.01).
One builder (build_salary_run_entry_lines) for the booking and the journal preview, so a rule cannot live in one and
be missing in the other; create_salary_run_entries posts exactly those lines.

Computed on the TS's doubles; each line's amounts are the öre-rounded Decimal of that double (debit_natural /
credit_natural, or from_double of a roundOre / Math.round(x*100)/100), which js_stringify writes as the TS's number.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.bookkeeping.engine import find_fiscal_period
from api.bookkeeping.journal_entry_batch import create_journal_entries
from api.bookkeeping.line_side import credit_natural, debit_natural
from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.js_json import js_number, utf16_sort_key
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key, normalize_line_dimensions
from api.dimensions.rules import apply_dimension_rules, fetch_active_dimension_rules, is_dimension_rule_exempt_source
from api.money import from_double, js_math_round, js_round2, round_ore_double, to_double
from api.salary.account_mapping import SALARY_ACCOUNTS, get_line_item_account, is_tax_free_reimbursement_type
from api.salary.declared_avgifter import compute_declared_avgifter_with_overrides, is_f_skatt_status, resolve_declared_avgifter_params
from api.salary.lonevaxling import calculate_lone_vaxling_pension_provision
from api.salary.rows import attempt, db_message, insert_many_returning, json_rows
from api.salary.text_rows import is_text_row
from api.salary.vacation_liability_method import run_remeasures_vacation_liability
from api.salary.vacation_liability_remeasure import plan_vacation_liability_remeasure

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
      if is_text_row(li):
        continue  # words on the payslip, no money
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
  if not all(e.get("avgifter_amount_overridden") is True or isinstance(e.get("avgifter_basis"), int | float | Decimal) for e in employees):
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


async def create_salary_run_entries(session: AsyncSession, company_id: Any, user_id: Any, run: dict[str, Any]) -> dict[str, Any]:
  """The run's 1-4 vouchers (salary; avgifter, vacation and pension when they have anything to post), all with
  source_type 'salary_payment' and source_id = the run id, posted through create_journal_entries: every voucher
  passes the engine's checks before the first is numbered. Retry-safe: a posted voucher of the run that is exactly
  the one this booking would post is adopted, never posted again; one that matches nothing stops the booking with
  SalaryRunPartiallyBookedError. Returns {salaryEntry, avgifterEntry, vacationEntry, pensionEntry}."""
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
  remeasure = run_remeasures_vacation_liability(run.get("calculation_params"))
  remeasure_lines = (await plan_run_vacation_remeasure(session, company_id, run))["lines"] if remeasure else None
  await _ensure_salary_accounts_exist(session, company_id, user_id, posting_run, bank_account)

  # The line sets come from the builder the preview renders, so what the user approved on screen is what posts.
  built = build_salary_run_entry_lines(posting_run, desc, bank_account, remeasure_lines)
  vouchers: list[dict[str, Any]] = [{"slot": "salary", "description": desc, "lines": built["salaryLines"]}]
  if built["avgifterLines"]:
    vouchers.append({"slot": "avgifter", "description": f"{desc}: Arbetsgivaravgifter", "lines": built["avgifterLines"]})
  if built["vacationLines"]:
    vouchers.append({"slot": "vacation", "description": vacation_voucher_description(desc, remeasure), "lines": built["vacationLines"]})
  if built["pensionLines"]:
    vouchers.append({"slot": "pension", "description": f"{desc}: Pensionsavsättning", "lines": built["pensionLines"]})

  adopted = await _adopt_posted_run_vouchers(session, company_id, run["id"], entry_date, vouchers)
  pending = [v for v in vouchers if v["slot"] not in adopted]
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
  created = await create_journal_entries(session, company_id, user_id, inputs)

  by_slot = dict(adopted)
  for index, voucher in enumerate(pending):
    by_slot[voucher["slot"]] = created[index]
  salary_entry = by_slot.get("salary")
  if not salary_entry:
    raise SalaryEntriesError("Lönekörningens verifikationer kunde inte bokföras.")
  return {
    "salaryEntry": salary_entry,
    "avgifterEntry": by_slot.get("avgifter"),
    "vacationEntry": by_slot.get("vacation"),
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


async def _ensure_salary_accounts_exist(session: AsyncSession, company_id: Any, user_id: Any, run: dict[str, Any], bank_account: str) -> None:
  """Every BAS account the run references exists in chart_of_accounts: a company seeded with the minimal chart is
  missing many 7xxx/29xx accounts, so they are created from the BAS reference on the first salary booking."""
  needed: dict[str, None] = dict.fromkeys(SALARY_ACCOUNTS.values())
  needed[bank_account] = None
  for emp in run["employees"]:
    needed[get_employee_salary_account(emp["employment_type"])] = None
    for li in emp["line_items"]:
      account = li.get("account_number") or get_line_item_account(li["item_type"], emp["employment_type"])
      if account:
        needed[account] = None

  existing = await attempt(
    session,
    "SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(CAST(:n AS text[]))",
    {"c": company_id, "n": list(needed)},
  )
  if existing.error is not None:
    raise SalaryEntriesError(f"Kunde inte läsa kontoplanen: {db_message(existing.error)}")
  existing_set = {r["account_number"] for r in existing.rows}
  missing = [n for n in needed if n not in existing_set]
  if not missing:
    return

  inserts: list[dict[str, Any]] = []
  for account_number in missing:
    ref = get_bas_reference(account_number)
    if ref:
      inserts.append(
        {
          "user_id": str(user_id),
          "company_id": str(company_id),
          "account_number": account_number,
          "account_name": ref["account_name"],
          "account_class": ref["account_class"],
          "account_group": ref["account_group"],
          "account_type": ref["account_type"],
          "normal_balance": ref["normal_balance"],
          "sru_code": ref.get("sru_code"),
          "k2_excluded": ref.get("k2_excluded"),
          "plan_type": "full_bas",
          "is_active": True,
          "is_system_account": False,
        }
      )
      continue
    # Fallback: should not happen for salary accounts.
    class_num = int(account_number[0]) if account_number[:1].isdigit() else None
    inserts.append(
      {
        "user_id": str(user_id),
        "company_id": str(company_id),
        "account_number": account_number,
        "account_name": f"Konto {account_number}",
        "account_class": class_num,
        "account_group": account_number[:2],
        "account_type": "expense" if class_num is not None and class_num >= 4 else "liability" if class_num == 2 else "asset",
        "normal_balance": "debit" if class_num is not None and (class_num <= 1 or class_num >= 4) else "credit",
        "plan_type": "full_bas",
        "is_active": True,
        "is_system_account": False,
      }
    )
  # supabase-js writes a key one row lacks as null (defaultToNull), so every row carries the union of keys.
  keys = list(dict.fromkeys(k for row in inserts for k in row))
  inserted = await insert_many_returning(session, "chart_of_accounts", [{k: row.get(k) for k in keys} for row in inserts], returning="id")
  if inserted.error is not None and "duplicate" not in db_message(inserted.error):
    raise SalaryEntriesError(f"Kunde inte skapa saknade konton: {db_message(inserted.error)}")
  log.info(f"Auto-created {len(missing)} missing salary accounts: {', '.join(missing)}")
