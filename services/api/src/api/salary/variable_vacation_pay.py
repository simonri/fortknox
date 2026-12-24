"""Semesterlön för rörliga lönedelar under sammalöneregeln (port of src/lib/salary/variable-vacation-pay.ts).

Semesterlagen 16 a § tredje stycket: the semesterlön for variable pay is twelve percent of the variable pay that fell
due during the semesterår, paid within a month of its end (26 § andra stycket). The monthly salary keeps running through
the vacation and the semestertillägg covers the days; neither covers OB, övertid, bonus or provision.

Variable pay is every semesterlönegrundande wage addition on top of the monthly salary, minus semesterersättning itself.

A central kollektivavtal may let it be paid with each salary instead (2 a § andra stycket): a hand-entered
semesterersättning row marked settles_variable_vacation_pay. It settles its own payslip's variable pay and nothing else
(settled_with_salary), so a larger payment is refused (paid_with_salary_issue).

What fell due during a semesterår is paid by the first run after it, or by the final pay when the employment ends,
derived from the payslips themselves (payslip_variable_vacation_pay): no counter is stored. Only payslips calculated
under sammalöneregeln count; one under procentregeln already put its variable pay into the 12 % base.

Ported early by salary.delta.06 (what the engine reads) and salary.delta.08 (the rest). Computed on the TS's doubles.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import format_currency
from api.money import round_ore_double, sum_ore, to_double
from api.salary.calculated_line_items import VACATION_COMPENSATION_SOURCE
from api.salary.line_item_roles import is_base_salary_display_line, line_types_with_role
from api.salary.rows import attempt, json_rows
from api.salary.vacation_year import get_vacation_year_bounds, get_vacation_year_start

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


def _stored_amount(line: Mapping[str, Any]) -> float:
  amount = line.get("amount")
  return to_double(amount) if amount is not None else 0.0


def _engine_line(line: Mapping[str, Any]) -> dict[str, Any]:
  """A stored salary_line_items row in the shape the definition reads."""
  return {
    "itemType": line["item_type"],
    "amount": _stored_amount(line),
    "isTaxable": line.get("is_taxable") is True,
    "isVacationBasis": line.get("is_vacation_basis") is True,
    "isGrossDeduction": line.get("is_gross_deduction") is True,
    "isNetDeduction": line.get("is_net_deduction") is True,
    "settlesVariableVacationPay": line.get("settles_variable_vacation_pay") is True,
  }


def is_variable_vacation_payout_line(line: Mapping[str, Any]) -> bool:
  """The engine-derived semesterersättning row of a sammalöneregeln payslip: the variable vacation pay paid out."""
  return line.get("item_type") == "semesterersattning" and line.get("calculation_source") == VACATION_COMPENSATION_SOURCE


def breakdown_is_sammaloneregeln(breakdown: Any) -> bool:
  """True when the stored calculation breakdown's accrual step names sammalöneregeln."""
  steps = breakdown.get("steps") if isinstance(breakdown, Mapping) else None
  if not isinstance(steps, list):
    return False
  labels = [step.get("label") for step in steps if isinstance(step, Mapping)]
  return any(isinstance(label, str) and label.startswith("Semesteravsättning") and "sammalöneregeln" in label for label in labels)


# Run statuses whose pay has fallen due (the YTD rule, api.salary.ytd).
DUE_STATUSES = ("approved", "paid", "booked")


@dataclass(frozen=True, slots=True)
class VariablePayRun:
  """One of the employee's payslips, reduced to what the variable vacation pay reads."""

  salary_run_id: str
  payment_date: str
  status: str
  # Calculated under sammalöneregeln (its breakdown says so).
  sammaloneregeln: bool
  variable_pay: float
  # Variable vacation pay this payslip paid out (the engine-derived row).
  payout: float
  # Paid with this salary under a kollektivavtal.
  paid_with_salary: float = 0


def summarize_payslip(
  *, salary_run_id: str, payment_date: str, status: str, calculation_breakdown: Any, lines: Sequence[Mapping[str, Any]], salary_type: str | None = None
) -> VariablePayRun:
  """The summary of a stored payslip. salary_type is the pay type it was calculated with: its Grundlön/Timlön row shows
  the fixed base and is never variable pay (unknown, every base-salary row is left out)."""
  sammaloneregeln = breakdown_is_sammaloneregeln(calculation_breakdown)
  return VariablePayRun(
    salary_run_id=salary_run_id,
    payment_date=payment_date,
    status=status,
    sammaloneregeln=sammaloneregeln,
    variable_pay=sammalone_variable_pay([_engine_line(line) for line in lines if not is_base_salary_display_line(line["item_type"], [salary_type])]),
    # Under vacation_rule 'semesterersattning' the same provenance is that rule's per-run payout, not this one.
    payout=_sum_ore([_stored_amount(line) for line in lines if is_variable_vacation_payout_line(line)]) if sammaloneregeln else 0,
    paid_with_salary=variable_vacation_paid_with_salary([_engine_line(line) for line in lines if not line.get("calculation_source")]) if sammaloneregeln else 0,
  )


@dataclass(frozen=True, slots=True)
class VariableVacationPayWindow:
  """Variable pay that fell due in [earned_from, earned_to) is owed; payouts made in [paid_from, paid_to) settle it.
  split_at is the start of the second semesterår when the earned window spans two: what was paid with the salary
  settles its own year only, so a surplus is never set off against the next year's."""

  earned_from: str
  earned_to: str
  paid_from: str
  paid_to: str
  split_at: str | None = None


@dataclass(frozen=True, slots=True)
class VariableVacationPayOwed:
  variable_pay: float
  # Payslips the variable pay came from.
  run_count: int
  rate: float
  owed: float
  # Every payment that settles it: the payouts and what was paid with the salary (paid_with_salary).
  already_paid: float
  paid_with_salary: float
  # Never below zero: an overpayment is not clawed back.
  unpaid: float


def variable_vacation_pay_owed(
  *,
  runs: Sequence[VariablePayRun],
  rate: float,
  window: VariableVacationPayWindow,
  extra_variable_pay: float = 0,
  extra_paid_with_salary: float = 0,
) -> VariableVacationPayOwed:
  """The variable vacation pay owed for a window, less what was already paid.

  Earned: due payslips (approved, paid, booked) calculated under sammalöneregeln in the earned window, plus
  extra_variable_pay (a final payslip still being calculated). Paid: the payout rows in the paid window not superseded
  by a correction, whatever their status, so two draft runs never both pay it; and what each earning payslip paid with
  the salary, at most its own variable pay's semesterlön."""
  due = [r for r in runs if r.status in DUE_STATUSES and r.sammaloneregeln and window.earned_from <= r.payment_date < window.earned_to]
  earned = [r for r in due if r.variable_pay != 0]
  variable_pay = _sum_ore([*(r.variable_pay for r in earned), extra_variable_pay])
  paid_out = _sum_ore([r.payout for r in runs if r.status != "corrected" and window.paid_from <= r.payment_date < window.paid_to])

  def settled_in(start: str, end: str, last: bool) -> float:
    """One semesterår's payments with the salary, at most that year's semesterlön: the extra payslip belongs to the last."""
    year_runs = [r for r in due if start <= r.payment_date < end]
    settled = _sum_ore(
      [
        *(settled_with_salary(r.paid_with_salary, r.variable_pay, rate) for r in year_runs),
        settled_with_salary(extra_paid_with_salary, extra_variable_pay, rate) if last else 0,
      ]
    )
    year_variable_pay = _sum_ore([*(r.variable_pay for r in year_runs), extra_variable_pay if last else 0])
    return min(settled, own_variable_vacation_pay(year_variable_pay, rate))

  years = (
    [(window.earned_from, window.split_at, False), (window.split_at, window.earned_to, True)]
    if window.split_at
    else [(window.earned_from, window.earned_to, True)]
  )
  paid_with_salary = _sum_ore([settled_in(*year) for year in years])
  already_paid = _sum_ore([paid_out, paid_with_salary])
  owed = round_ore_double(variable_pay * rate)
  return VariableVacationPayOwed(
    variable_pay=variable_pay,
    run_count=len(earned) + (1 if extra_variable_pay != 0 else 0),
    rate=rate,
    owed=owed,
    already_paid=already_paid,
    paid_with_salary=paid_with_salary,
    unpaid=max(0.0, round_ore_double(owed - already_paid)),
  )


def previous_vacation_year_start(year_start: str) -> str:
  return f"{int(year_start[0:4]) - 1}{year_start[4:]}"


@dataclass(frozen=True, slots=True)
class PayslipVariableVacationPay:
  # The semesterår whose variable pay is paid (the running year too on a final pay).
  year_start: str
  # Exclusive end of the last year covered.
  covered_to: str
  final_settlement: bool
  owed: VariableVacationPayOwed


def payslip_variable_vacation_pay(
  *,
  payment_date: str,
  basis: str,
  rate: float,
  runs: Sequence[VariablePayRun],
  final_settlement: bool,
  this_run_variable_pay: float,
  this_run_paid_with_salary: float = 0,
) -> PayslipVariableVacationPay:
  """What a payslip paid on `payment_date` owes: normally the semesterår that ended before it (26 § andra stycket); on
  a final pay the running year too, with this payslip's own variable pay (29 §) and what it pays with the salary."""
  current_start = get_vacation_year_start(payment_date, basis)
  current_end = get_vacation_year_bounds(current_start)["end"]
  previous_start = previous_vacation_year_start(current_start)
  covered_to = current_end if final_settlement else current_start
  owed = variable_vacation_pay_owed(
    runs=runs,
    rate=rate,
    window=VariableVacationPayWindow(
      earned_from=previous_start,
      earned_to=covered_to,
      paid_from=current_start,
      paid_to=current_end,
      split_at=current_start if final_settlement else None,
    ),
    extra_variable_pay=this_run_variable_pay if final_settlement else 0,
    extra_paid_with_salary=this_run_paid_with_salary if final_settlement else 0,
  )
  return PayslipVariableVacationPay(year_start=previous_start, covered_to=covered_to, final_settlement=final_settlement, owed=owed)


def unpaid_variable_vacation_pay_at_year_end(*, closing_year_start: str, rate: float, runs: Sequence[VariablePayRun]) -> VariableVacationPayOwed:
  """The unpaid variable vacation pay at the end of the closing vacation year (the semesterårsavslut's liability): the
  closing year's and the year before's variable pay, less every payout made during the closing year."""
  closing_end = get_vacation_year_bounds(closing_year_start)["end"]
  return variable_vacation_pay_owed(
    runs=runs,
    rate=rate,
    window=VariableVacationPayWindow(
      earned_from=previous_vacation_year_start(closing_year_start),
      earned_to=closing_end,
      paid_from=closing_year_start,
      paid_to=closing_end,
      split_at=closing_year_start,
    ),
  )


def vacation_year_label(year_start: str, basis: str) -> str:
  """The semesterår as the payslip names it: "2025", or "2025/2026" for April to March."""
  year = int(year_start[0:4])
  return str(year) if basis == "calendar" else f"{year}/{year + 1}"


async def load_variable_pay_runs(
  session: AsyncSession, *, company_id: Any, employee_ids: Sequence[str], from_: str, to: str, exclude_run_id: str | None = None
) -> dict[str, list[VariablePayRun]]:
  """Every payslip of the given employees paid in [from_, to), summarised per employee. exclude_run_id leaves out the
  run being calculated, whose own lines are in memory. A failed read raises."""
  by_employee: dict[str, list[VariablePayRun]] = {}
  if not employee_ids:
    return by_employee
  result = await attempt(
    session,
    """
      SELECT sre.employee_id, sre.salary_type, sre.calculation_breakdown, r.id AS run_id, r.payment_date, r.status,
             coalesce((SELECT jsonb_agg(to_jsonb(li)) FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb) AS lines
      FROM salary_run_employees sre
      JOIN salary_runs r ON r.id = sre.salary_run_id
      WHERE sre.company_id = :c AND sre.employee_id = ANY(CAST(CAST(:e AS text[]) AS uuid[]))
        AND r.payment_date >= CAST(:s AS text)::date AND r.payment_date < CAST(:t AS text)::date
      ORDER BY sre.id
    """,
    {"c": company_id, "e": list(employee_ids), "s": from_, "t": to},
  )
  if result.error is not None:
    raise result.error
  for row in json_rows(result):
    if row["run_id"] == exclude_run_id:
      continue
    by_employee.setdefault(row["employee_id"], []).append(
      summarize_payslip(
        salary_run_id=row["run_id"],
        payment_date=row["payment_date"],
        status=row["status"],
        calculation_breakdown=row["calculation_breakdown"],
        lines=row["lines"],
        salary_type=row["salary_type"],
      )
    )
  return by_employee
