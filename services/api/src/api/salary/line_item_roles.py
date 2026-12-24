"""What every payslip line type does to the pay: one explicit role per type (port of src/lib/salary/line-item-roles.ts,
ported early by salary.delta.02).

The role settles the row's five flags and what the sign of its amount means, whichever door writes it: the API and MCP
doors used to default every type to pay and store what the caller sent.

Grundlön and Timlön are the one pair whose meaning depends on the payslip. The calculation prices the base pay of the
employee's pay type itself and writes a row of that type to show it: that row is a display, never an input. A row of
the other base type is ordinary pay on top of it, such as extra hours at timlön on a monthly payslip (crm#1331). The
pay type, not a stored marker, says which row is the display.
"""

from collections.abc import Sequence
from typing import Any, Literal

type PayslipLineRole = Literal[
  "base_salary",  # Grundlön or Timlön: the display of the base pay on its own pay type, an addition on the other
  "addition",  # summed into gross pay with its sign
  "absence",  # signed absence (sjuklön, karens, VAB, föräldraledighet, tjänstledighet, semester)
  "gross_deduction",  # bruttolöneavdrag
  "benefit",  # förmånsvärde: in the tax base and the avgiftsunderlag, not paid out
  "net_deduction",  # nettolöneavdrag
  "reimbursement",  # kostnadsersättning: paid out with the net, outside gross
  "net_rounding",  # written from the result, never an input
  "text",  # words only: never reaches the calculation, the booking or the AGI
]
type PayslipLineSign = Literal["positive", "negative", "repayable", "signed", "none"]

PAYSLIP_LINE_ROLES: dict[str, PayslipLineRole] = {
  "monthly_salary": "base_salary",
  "hourly_salary": "base_salary",
  "overtime": "addition",
  "overtime_50": "addition",
  "overtime_100": "addition",
  "ob_weekday_evening": "addition",
  "ob_weekend": "addition",
  "ob_night": "addition",
  "ob_holiday": "addition",
  "bonus": "addition",
  "commission": "addition",
  "gross_deduction_pension": "gross_deduction",
  "gross_deduction_other": "gross_deduction",
  "benefit_car": "benefit",
  "benefit_housing": "benefit",
  "benefit_meals": "benefit",
  "benefit_wellness": "benefit",
  "benefit_bike": "benefit",
  "benefit_other": "benefit",
  "sick_karens": "absence",
  "sick_day2_14": "absence",
  "sick_day15_plus": "absence",
  "vab": "absence",
  "parental_leave": "absence",
  "unpaid_leave": "absence",
  "vacation": "absence",
  "semesterersattning": "addition",
  "traktamente_taxfree": "reimbursement",
  "traktamente_taxable": "addition",
  "mileage_taxfree": "reimbursement",
  "mileage_taxable": "addition",
  "expense_reimbursement": "reimbursement",
  "net_deduction_advance": "net_deduction",
  "net_deduction_union": "net_deduction",
  "net_deduction_benefit_payment": "net_deduction",
  "net_deduction_other": "net_deduction",
  "oresavrundning": "net_rounding",
  "correction": "addition",
  "other": "addition",
  "text": "text",
}

# No pay: words, a kostnadsersättning at or under the schablon, the öresavrundning.
_NO_PAY = {"is_taxable": False, "is_avgift_basis": False, "is_vacation_basis": False, "is_gross_deduction": False, "is_net_deduction": False}
# A wage: taxed, in the avgiftsunderlag, semesterlönegrundande.
_WAGE = {**_NO_PAY, "is_taxable": True, "is_avgift_basis": True, "is_vacation_basis": True}
_NOT_VACATION_BASIS = {**_WAGE, "is_vacation_basis": False}
# Lowers the tax base and the avgiftsunderlag, stays out of the semester base. The absence rows carry the same flags:
# the engine reads them by type, so is_gross_deduction only drives their booking split there.
_GROSS_DEDUCTION = {**_NOT_VACATION_BASIS, "is_gross_deduction": True}
_NET_DEDUCTION = {**_NO_PAY, "is_net_deduction": True}

_FLAGS_BY_ROLE: dict[PayslipLineRole, dict[str, bool]] = {
  "base_salary": _WAGE,
  "addition": _WAGE,
  "absence": _GROSS_DEDUCTION,
  "gross_deduction": _GROSS_DEDUCTION,
  "benefit": _NOT_VACATION_BASIS,
  "net_deduction": _NET_DEDUCTION,
  "reimbursement": _NO_PAY,
  "net_rounding": _NO_PAY,
  "text": _NO_PAY,
}

# The types whose flags their role does not settle.
_FLAGS_BY_TYPE: dict[str, dict[str, bool]] = {
  # Above Skatteverket's schablon: taxed as salary, not semestergrundande.
  "traktamente_taxable": _NOT_VACATION_BASIS,
  "mileage_taxable": _NOT_VACATION_BASIS,
  # Semesterlön earns no semesterlön (SemL 16 §).
  "semesterersattning": _NOT_VACATION_BASIS,
  "vacation": _NOT_VACATION_BASIS,
  # Försäkringskassan's phase: no pay from the employer, so no underlag.
  "sick_day15_plus": {**_GROSS_DEDUCTION, "is_avgift_basis": False},
  # Not semesterlönegrundande, so the pay never earned lowers the base; the row stays out of the gross deduction total.
  "unpaid_leave": _WAGE,
}

# positive: above zero or it means nothing (a förmånsvärde received, a kostnadsersättning paid out). negative: a
# bruttolöneavdrag; pay handed back before tax is a `correction` row. repayable: a nettolöneavdrag, below zero withholds
# and above zero repays. signed: pay and absence, summed with their sign. none: a text row has no amount.
_SIGN_BY_ROLE: dict[PayslipLineRole, PayslipLineSign] = {
  "base_salary": "signed",
  "addition": "signed",
  "absence": "signed",
  "gross_deduction": "negative",
  "benefit": "positive",
  "net_deduction": "repayable",
  "reimbursement": "positive",
  "net_rounding": "signed",
  "text": "none",
}


def payslip_line_flags(item_type: str) -> dict[str, bool]:
  """The five flags of a payslip row: what the row is, never what a door said. Every writer of salary_line_items takes
  them from here."""
  return dict(_FLAGS_BY_TYPE.get(item_type) or _FLAGS_BY_ROLE[PAYSLIP_LINE_ROLES[item_type]])


def payslip_line_sign(item_type: str) -> PayslipLineSign:
  return _SIGN_BY_ROLE[PAYSLIP_LINE_ROLES[item_type]]


def is_deduction_line_type(item_type: str) -> bool:
  """A bruttolöneavdrag or nettolöneavdrag: withheld from the pay, so stored negative when entered."""
  return payslip_line_sign(item_type) in ("negative", "repayable")


def line_types_with_role(*roles: PayslipLineRole) -> list[str]:
  return [item_type for item_type, role in PAYSLIP_LINE_ROLES.items() if role in roles]


def is_base_salary_line_type(item_type: Any) -> bool:
  return item_type in ("monthly_salary", "hourly_salary")


def base_salary_line_type(salary_type: str) -> str:
  """The display line a pay type is shown with: Grundlön or Timlön."""
  return "monthly_salary" if salary_type == "monthly" else "hourly_salary"


def is_base_salary_display_line(item_type: Any, pay_types: Sequence[str | None]) -> bool:
  """True for a payslip's Grundlön or Timlön display row: a base-salary row of the base type of one of the pay types.
  Several are passed while a payslip changes pay type (the run's snapshot and the employee's current one). With no
  known pay type every base-salary row is the display, so an unknown payslip never counts its base pay twice."""
  if not is_base_salary_line_type(item_type):
    return False
  known = [t for t in pay_types if t in ("monthly", "hourly")]
  return not known or any(base_salary_line_type(t) == item_type for t in known)
