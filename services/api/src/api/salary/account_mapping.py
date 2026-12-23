"""BAS accounts for payslip line types and the salary verifikat (port of src/lib/salary/account-mapping.ts, ported early
by salary.api.01). Account numbers are strings.

`salary_line_items.account_number` is an explicit override only: NULL means the default, resolved at booking from the
item type, the employment type and the personnel category (`line_item_account`)."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, TypedDict

from api.money import round_ore

TAX_FREE_REIMBURSEMENT_TYPES = ("expense_reimbursement", "traktamente_taxfree", "mileage_taxfree")


def is_tax_free_reimbursement_type(item_type: str) -> bool:
  return item_type in TAX_FREE_REIMBURSEMENT_TYPES


# Every item type that books money. A text row (item_type 'text') carries words only and has no account.
LINE_ITEM_ACCOUNTS: dict[str, str] = {
  "monthly_salary": "7210",
  "hourly_salary": "7210",
  "overtime": "7210",
  "overtime_50": "7210",
  "overtime_100": "7210",
  "ob_weekday_evening": "7210",
  "ob_weekend": "7210",
  "ob_night": "7210",
  "ob_holiday": "7210",
  "bonus": "7210",
  "commission": "7210",
  "gross_deduction_pension": "7218",
  "gross_deduction_other": "7210",
  "benefit_car": "7385",
  "benefit_housing": "7381",
  "benefit_meals": "7382",
  "benefit_wellness": "7699",
  "benefit_bike": "7388",
  "benefit_other": "7389",
  "sick_karens": "7281",
  "sick_day2_14": "7281",
  "sick_day15_plus": "7281",
  "vab": "7210",
  "parental_leave": "7210",
  "unpaid_leave": "7210",
  "vacation": "7285",
  "semesterersattning": "7285",
  "traktamente_taxfree": "7321",
  "traktamente_taxable": "7322",
  "mileage_taxfree": "7331",
  "mileage_taxable": "7332",
  "expense_reimbursement": "2820",
  "net_deduction_advance": "1613",
  "net_deduction_union": "2794",
  "net_deduction_benefit_payment": "7385",
  "net_deduction_other": "2799",
  "oresavrundning": "3740",
  "correction": "7210",
  "other": "7210",
}


SALARY_LINE_ITEM_TYPES = tuple(LINE_ITEM_ACCOUNTS)


def base_line_item_account(item_type: str) -> str:
  """The item type's account before any employee context: the tjänsteman account for wage types, the fixed account for
  everything else. For callers with no employee; a payslip line resolves through `line_item_account`."""
  return LINE_ITEM_ACCOUNTS[item_type]


@dataclass(frozen=True, slots=True)
class SalaryAccountContext:
  """Who a salary line is booked for. `personnel_category` is read only for employment type 'employee' (arbetare book
  the 70xx series, tjänstemän 72xx); missing reads tjänsteman."""

  employment_type: str
  personnel_category: str | None = None


# Företagsledare: 7220 löner, 7282 sjuklöner, 7286 semesterlöner.
_OWNER_ACCOUNTS = {"7210": "7220", "7281": "7282", "7285": "7286"}
# Styrelsearvoden.
_BOARD_ACCOUNTS = {"7210": "7240"}
# Kollektivanställda. OB and övertid follow the base wage account to 7010.
_ARBETARE_ACCOUNTS = {"7210": "7010", "7218": "7018", "7281": "7081", "7285": "7082"}


def line_item_account(item_type: str, ctx: SalaryAccountContext) -> str:
  """The account a payslip line books on when it carries no override: owners on the företagsledare accounts, board
  members on 7240, arbetare on the 70xx series, everyone else on the item type's base account."""
  base = LINE_ITEM_ACCOUNTS[item_type]
  if ctx.employment_type == "company_owner":
    return _OWNER_ACCOUNTS.get(base, base)
  if ctx.employment_type == "board_member":
    return _BOARD_ACCOUNTS.get(base, base)
  if ctx.personnel_category == "arbetare":
    return _ARBETARE_ACCOUNTS.get(base, base)
  return base


def get_line_item_account(item_type: str, employment_type: str = "employee") -> str:
  """`line_item_account` without a personnel category, None for a type that books no money: the resolver of the
  previous pin, for the callers salary.delta.12-15 move to `line_item_account`."""
  if item_type not in LINE_ITEM_ACCOUNTS:
    return None  # type: ignore[return-value]
  return line_item_account(item_type, SalaryAccountContext(employment_type))


def net_deduction_account(item_type: str, benefit_type: str | None, ctx: SalaryAccountContext) -> str:
  """The account a net deduction books on without an override. A benefit payment that names its benefit lowers the
  cost of that benefit (bostad 7381, kost 7382, bil 7385); unnamed, it keeps the item type's 7385."""
  benefit_item_type = f"benefit_{benefit_type}"
  if item_type == "net_deduction_benefit_payment" and benefit_type and benefit_item_type in LINE_ITEM_ACCOUNTS:
    return line_item_account(benefit_item_type, ctx)
  return line_item_account(item_type, ctx)


def is_cached_default_account(item_type: str, account: str | None, employment_type: str) -> bool:
  """Whether a stored line account is a default the old code cached on the line rather than a deliberate override: the
  base account, or the owner/board account of that employment type. Utlägg lines carry the claim's liability account,
  never a cached default."""
  if not account or item_type == "expense_reimbursement" or item_type not in LINE_ITEM_ACCOUNTS:
    return False
  return account in (
    base_line_item_account(item_type),
    line_item_account(item_type, SalaryAccountContext(employment_type, "tjansteman")),
  )


type VacationLiabilityChangeAccount = Literal["7090", "7290"]


class VacationLiabilityWeight(TypedDict):
  account: VacationLiabilityChangeAccount
  liability: Decimal


class VacationLiabilityPart(TypedDict):
  account: VacationLiabilityChangeAccount
  amount: Decimal


def vacation_liability_change_account(ctx: SalaryAccountContext) -> VacationLiabilityChangeAccount:
  """Förändring av semesterlöneskuld for one employee: 7090 for arbetare, 7290 for tjänstemän, owners and board
  members, the same rule as the wage account."""
  return "7090" if line_item_account("monthly_salary", ctx) == "7010" else "7290"


def split_vacation_liability_change(employees: Sequence[VacationLiabilityWeight], amount: Decimal) -> list[VacationLiabilityPart]:
  """Split a change of the vacation liability over the employees' 7090/7290 accounts, pro rata by liability. The
  largest part absorbs the rounding, so the parts sum to `amount` exactly. Without any positive liability the split is
  by headcount, and without employees it is all 7290."""
  total = round_ore(amount)
  if total == 0:
    return []
  by_liability: dict[VacationLiabilityChangeAccount, Decimal] = {}
  by_headcount: dict[VacationLiabilityChangeAccount, Decimal] = {}
  for emp in employees:
    account = emp["account"]
    by_liability[account] = by_liability.get(account, Decimal(0)) + max(Decimal(0), emp["liability"])
    by_headcount[account] = by_headcount.get(account, Decimal(0)) + 1
  weights = by_liability if any(w > 0 for w in by_liability.values()) else by_headcount
  weighted = sorted(((account, w) for account, w in weights.items() if w > 0), key=lambda item: -item[1])
  if not weighted:
    return [{"account": "7290", "amount": total}]
  weight_sum = sum((w for _, w in weighted), Decimal(0))
  parts: list[VacationLiabilityPart] = [{"account": account, "amount": round_ore(total * w / weight_sum)} for account, w in weighted]
  parts[0]["amount"] = round_ore(parts[0]["amount"] + total - sum((p["amount"] for p in parts), Decimal(0)))
  return sorted((p for p in parts if p["amount"] != 0), key=lambda p: p["account"])


SALARY_ACCOUNTS = {
  "SALARY_EMPLOYEE": "7210",
  "SALARY_OWNER": "7220",
  "SALARY_BOARD": "7240",
  "SICK_PAY": "7281",
  "VACATION_PAY": "7285",
  "TAX_WITHHELD": "2710",
  "AVGIFTER_EXPENSE": "7510",
  "AVGIFTER_LIABILITY": "2731",
  "ORESUTJAMNING": "3740",
  "VACATION_ACCRUAL_EXPENSE": "7290",
  "VACATION_ACCRUAL_LIABILITY": "2920",
  "VACATION_AVGIFTER_EXPENSE": "7519",
  "VACATION_AVGIFTER_LIABILITY": "2940",
  "PENSION_EXPENSE": "7410",
  "PENSION_LIABILITY": "2740",
  "SLP_EXPENSE": "7533",
  "SLP_LIABILITY": "2514",
}
