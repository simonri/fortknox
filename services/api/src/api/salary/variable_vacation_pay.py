"""Semesterlön för rörliga lönedelar under sammalöneregeln (port of src/lib/salary/variable-vacation-pay.ts).

Semesterlagen 16 a § tredje stycket: the semesterlön for variable pay is twelve percent of the variable pay that fell
due during the semesterår, paid within a month of its end (26 § andra stycket). The monthly salary keeps running through
the vacation and the semestertillägg covers the days; neither covers OB, övertid, bonus or provision.

Variable pay is every semesterlönegrundande wage addition on top of the monthly salary, minus semesterersättning itself.

A central kollektivavtal may let it be paid with each salary instead (2 a § andra stycket): a hand-entered
semesterersättning row marked settles_variable_vacation_pay. It settles its own payslip's variable pay and nothing else
(settled_with_salary), so a larger payment is refused (paid_with_salary_issue).

Ported early by salary.delta.06: what the engine reads. The per-run summaries, the payout after the semesterår and the
year-end liability come with salary.api.13.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.common.format import format_currency
from api.money import round_ore_double, sum_ore, to_double
from api.salary.line_item_roles import line_types_with_role

# The engine's Step 2 addition types without semesterersättning. A base-salary line that reaches these functions is pay
# on top (extra hours at timlön on a monthly payslip): the payslip's own display row must be left out by the caller.
VARIABLE_PAY_ITEM_TYPES: tuple[str, ...] = tuple(t for t in line_types_with_role("addition", "base_salary") if t != "semesterersattning")


def _sum_ore(amounts: list[float]) -> float:
  return to_double(sum_ore(amounts))


def is_variable_pay_line(line: dict[str, Any]) -> bool:
  """True for a semesterlönegrundande wage addition on top of the monthly salary (engine-shaped line)."""
  return (
    line["itemType"] in VARIABLE_PAY_ITEM_TYPES
    and bool(line["isVacationBasis"])
    and bool(line["isTaxable"])
    and not line["isGrossDeduction"]
    and not line["isNetDeduction"]
  )


def sammalone_variable_pay(lines: Sequence[dict[str, Any]]) -> float:
  """The variable pay of one payslip, signed: a correction of earlier variable pay lowers it."""
  return _sum_ore([line["amount"] for line in lines if is_variable_pay_line(line)])


def _is_paid_with_salary_line(line: dict[str, Any]) -> bool:
  return line["itemType"] == "semesterersattning" and line.get("settlesVariableVacationPay") is True


def variable_vacation_paid_with_salary(lines: Sequence[dict[str, Any]]) -> float:
  """What the payslip pays of it with the salary, under a central kollektivavtal."""
  return _sum_ore([line["amount"] for line in lines if _is_paid_with_salary_line(line)])


def own_variable_vacation_pay(variable_pay: float, rate: float) -> float:
  """The semesterlön of one payslip's own variable pay: the most a payment with that salary settles."""
  return max(0.0, round_ore_double(variable_pay * rate))


def settled_with_salary(paid_with_salary: float, variable_pay: float, rate: float) -> float:
  """What a payslip's payment with the salary settles: its own variable pay's semesterlön at most, never below nothing.
  The accrual, the payout after the semesterår and the year-end liability all subtract this one figure."""
  return min(max(0.0, paid_with_salary), own_variable_vacation_pay(variable_pay, rate))


@dataclass(frozen=True, slots=True)
class PaidWithSalaryIssue:
  reason: Literal["not_sammaloneregeln", "not_positive", "above_own"]
  paid: float = 0
  own: float = 0


def paid_with_salary_issue(*, vacation_rule: str, lines: Sequence[dict[str, Any]], variable_pay: float, rate: float) -> PaidWithSalaryIssue | None:
  """Why the calculation refuses a payslip's marked rows, or None: the mark means something only under sammalöneregeln, a
  payment is above 0 kr, and one larger than the payslip's own variable pay earns would be paid again later."""
  marked = [line for line in lines if _is_paid_with_salary_line(line)]
  if not marked:
    return None
  if vacation_rule != "sammaloneregeln":
    return PaidWithSalaryIssue("not_sammaloneregeln")
  if any(not line["amount"] > 0 for line in marked):
    return PaidWithSalaryIssue("not_positive")
  paid = variable_vacation_paid_with_salary(marked)
  own = own_variable_vacation_pay(variable_pay, rate)
  return PaidWithSalaryIssue("above_own", paid, own) if paid > own else None


def paid_with_salary_issue_message(issue: PaidWithSalaryIssue) -> dict[str, str]:
  """The refusal's sentences: what is wrong and the fix, in both languages."""
  if issue.reason == "not_sammaloneregeln":
    return {
      "message": "Semesterlön rörliga lönedelar gäller bara en anställd med sammalöneregeln. Ta bort raden.",
      "message_en": "Vacation pay on variable pay applies only to an employee on sammalöneregeln. Remove the line.",
    }
  if issue.reason == "not_positive":
    return {
      "message": "Semesterlön rörliga lönedelar ska vara ett belopp över 0 kr. Ändra eller ta bort raden.",
      "message_en": "Vacation pay on variable pay must be an amount above 0 kr. Change or remove the line.",
    }
  paid, own = format_currency(issue.paid), format_currency(issue.own)
  return {
    "message": f"Semesterlön rörliga lönedelar på lönebeskedet ({paid}) är mer än semesterlönen på "
    + f"lönebeskedets egna rörliga lönedelar ({own}). Lägg raden på samma lönebesked som "
    + "övertiden, OB:n, bonusen eller provisionen den gäller, med högst det beloppet.",
    "message_en": f"Vacation pay on variable pay on this payslip ({paid}) is more than the vacation pay on "
    + f"its own variable pay ({own}). Put the line on the same payslip as the overtime, OB, "
    + "bonus or commission it is for, at most that amount.",
  }
