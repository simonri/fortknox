"""The year-end accrual proposals (src/lib/bokslut/accruals/accrual-detector.ts): the semesterlöneskuld adjustment the
wizard finds by itself, and the calculators behind the cards the user fills in. Nothing here posts."""

import re
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.accruals.types import AccrualLine, AccrualProposal, AccrualsProposal, VacationProposalEmployee
from api.common.format import intl_decimal
from api.money import Number, from_double, js_math_round, js_round2, to_double
from api.reports import service as reports
from api.salary.account_mapping import VacationLiabilityWeight, split_vacation_liability_change

# Sociala avgifter on accrued salary/vacation (K3 BFNAR 2012:1 ch.19, K2 BFNAR 2016:10 ch.16). Same rate as the
# regular AGI calculation.
AVGIFTER_RATE_ON_ACCRUED = Decimal("0.3142")

_ZERO = Decimal(0)


def _whole_kronor(amount: Number) -> Decimal:
  """`Math.round`, without its negative zero."""
  return from_double(js_math_round(to_double(amount))).to_integral_value() + _ZERO


def _next_day_iso(closing_date: str) -> str:
  """The accrual is reversed on the first day of the period following the closing date."""
  return (date.fromisoformat(closing_date) + timedelta(days=1)).isoformat()


def _line(account: str, debit: Decimal, credit: Decimal, description: str) -> AccrualLine:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "line_description": description}


class VacationLiabilityAssessment(NamedTuple):
  # None when there is no entry to propose; `notice` says why when the detector declined.
  proposal: AccrualProposal | None
  notice: str | None


async def assess_vacation_liability(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, *, closing_date: str, employee_detail: bool = False
) -> VacationLiabilityAssessment:
  """Propose an adjustment of semesterlöneskuld (vacation pay liability). Three rules drive the entry (BFNAR 2016:10
  ch.16 and the vacation-liability report):

  1. The delta is anchored against the current closing balance of 2920 (after any mid-year partial accruals and
     reversals), not the opening balance, which would misstate it by the in-period movements.
  2. Semesterlöneskuld is a balance-sheet carry-forward: 2920/2940 persist until the vacation is paid. The delta does
     not reverse on Jan 1 (that would zero the liability on day 1, a known Swedish bookkeeping error), so `reverses_on`
     is None.
  3. No employees in Fortknox is not the same as no vacation liability: a company whose payroll runs in another system
     carries 2920 from it. Proposing "target 0" would reverse the whole liability in one approvable card, so the
     detector declines and says why in `notice`.

  Per-employee figures are payroll data: `computation.employees` and the names in `warnings` appear only with
  `employee_detail`. Without it the warnings give counts.
  """
  if not closing_date[:1].isdigit():
    raise ValueError(f"Invalid closing date: {closing_date}")

  report = await reports.generate_vacation_liability(session, company_id, closing_date)
  # Reads 2920 (class 2), which no resultatavslut touches.
  trial_balance = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include")
  rows: list[dict[str, Any]] = report["rows"]

  # What 2920 should hold at year-end: the day-valued liability per employee (BFNAR 2016:10), not the report's booked
  # specification, which only restates what the runs and closes put on 2920.
  target_liability = _whole_kronor(report["totals"]["computedLiability"])
  row_2920 = next((row for row in trial_balance["rows"] if row["account_number"] == "2920"), None)
  current_liability = js_round2(to_double(row_2920["closing_credit"]) - to_double(row_2920["closing_debit"])) if row_2920 else _ZERO

  if not rows and abs(current_liability) >= 1:
    kr = intl_decimal(_whole_kronor(abs(current_liability)))
    return VacationLiabilityAssessment(
      None,
      f"Semesterlöneskuld {kr} kr på 2920 men inga anställda finns i Fortknox; "
      + "lön körs troligen i ett annat system. Ingen justering föreslås; stäm av skulden mot lönesystemet.",
    )

  delta_liability = to_double(target_liability) - to_double(current_liability)
  if abs(delta_liability) < 1:
    return VacationLiabilityAssessment(None, None)

  # Each side in whole kronor so the entry stays balanced, and avgifter on the same rounded delta.
  delta = _whole_kronor(delta_liability)
  avgifter_delta = _whole_kronor(to_double(delta) * to_double(AVGIFTER_RATE_ON_ACCRUED))
  amount, avgifter = abs(delta), abs(avgifter_delta)

  # An increase debits the förändring account, a decrease credits it. The cost side splits per category, pro rata by
  # each employee's 2920 share (7090 arbetare, 7290 everyone else); 2920 stays one line.
  is_increase = delta > 0
  weights: list[VacationLiabilityWeight] = [
    {"account": row["liabilityChangeAccount"], "liability": from_double(to_double(row["computedLiability"]))} for row in rows
  ]
  change_parts = split_vacation_liability_change(weights, amount)

  def cost(account: str, value: Decimal, description: str) -> AccrualLine:
    return _line(account, value if is_increase else _ZERO, _ZERO if is_increase else value, description)

  def liability(account: str, value: Decimal, description: str) -> AccrualLine:
    return _line(account, _ZERO if is_increase else value, value if is_increase else _ZERO, description)

  computation: dict[str, Any] = {
    "current_2920": current_liability,
    "closing_target": target_liability,
    "delta": delta,
    "avgifter_rate": AVGIFTER_RATE_ON_ACCRUED,
    "avgifter_delta": avgifter_delta,
    "employee_rows": len(rows),
    "vacation_year_start": report["vacationYearStart"],
  }
  if employee_detail:
    computation["employees"] = [_vacation_employee(row) for row in rows]

  accounts = "/".join(part["account"] for part in change_parts)
  return VacationLiabilityAssessment(
    {
      "kind": "vacation_liability_change",
      "label": f"{'Ökning' if is_increase else 'Minskning'} av semesterlöneskuld ({amount} kr + avgifter)",
      "description": (
        f"Justering av 2920 mot {accounts} plus 31,42 % sociala avgifter på 2940 mot 7519. Saldot på 2920 rullas vidare till nästa år (ingen vändning)."
      ),
      "amount": amount + avgifter,
      "lines": [
        *(cost(part["account"], part["amount"], "Förändring av semesterlöneskuld") for part in change_parts),
        liability("2920", amount, "Upplupna semesterlöner"),
        cost("7519", avgifter, "Sociala avgifter på upplupen semester (31,42 %)"),
        liability("2940", avgifter, "Upplupna sociala avgifter på semester"),
      ],
      "reverses_on": None,
      "warnings": _vacation_liability_warnings(rows, report["vacationYearStart"], closing_date, named=employee_detail),
      "computation": computation,
    },
    None,
  )


def _vacation_employee(row: dict[str, Any]) -> VacationProposalEmployee:
  """The figures the target is the sum of: valued days x day value + earning pay (procentregeln, the running
  intjänandeår) + variable pay (sammalöneregeln, rörliga lönedelar). Read from the report, nothing recomputed."""
  return {
    "employee_id": row["employeeId"],
    "employee_name": row["employeeName"],
    "employment_start": row["employmentStart"],
    "vacation_rule": row["vacationRule"],
    "entitled_days": row["vacationDaysEntitled"],
    "valued_days": row["liabilityDays"],
    "day_value": row["dayValue"],
    "day_value_estimated": row["dayValueEstimated"],
    "earning_pay": row["earningPay"],
    "variable_pay": row["variablePay"],
    "liability": row["computedLiability"],
  }


def _employee_count(count: int) -> str:
  return f"{count} {'anställd' if count == 1 else 'anställda'}"


def _vacation_liability_warnings(rows: Sequence[dict[str, Any]], vacation_year_start: str, closing_date: str, *, named: bool) -> list[str]:
  """What a reviewer should check before approving: a day value estimated from today's pay (procentregeln without the
  intjänandeår's payslips in Fortknox), and an employment that started inside the intjänandeår containing the closing
  date. Never blockers. Names the employees when `named`, otherwise counts them."""
  warnings: list[str] = []
  estimated = [row for row in rows if row["dayValueEstimated"]]
  if estimated:
    who = ", ".join(row["employeeName"] for row in estimated) if named else _employee_count(len(estimated))
    warnings.append(
      f"Dagvärdet är uppskattat från dagens lön för {who}: lönebesked för intjänandeåret saknas i Fortknox. Kontrollera semesterlöneskulden innan du godkänner."
    )
  started_inside = [row for row in rows if row["employmentStart"] and vacation_year_start < row["employmentStart"] <= closing_date]
  if started_inside:
    who = ", ".join(f"{row['employeeName']} ({row['employmentStart']})" for row in started_inside) if named else _employee_count(len(started_inside))
    warnings.append(f"Anställningen började under intjänandeåret för {who}: kontrollera antalet semesterdagar och semesterlöneskulden innan du godkänner.")
  return warnings


async def propose_vacation_liability_change(session: AsyncSession, company_id: UUID, fiscal_period_id: str, *, closing_date: str) -> AccrualProposal | None:
  """The proposal alone, for the accruals POST route. A declined assessment is None here too, so posting
  `vacation_liability_change` for a company without employees books nothing."""
  return (await assess_vacation_liability(session, company_id, fiscal_period_id, closing_date=closing_date)).proposal


def propose_audit_fee(input_: dict[str, Any]) -> AccrualProposal | None:
  """Accrue the audit or bokslut fee invoiced after year-end, reversed when the invoice arrives. `input_`: amount,
  closing_date, liability_account (2992 revision by default, 2991 bokslut).

  BAS 2026: 6420 is revisionsarvode (lagstadgad revision). Bokslutskostnader belong on 6590 (övriga externa tjänster):
  Skatteverket may query a 6420 debit without a revisor i bolaget."""
  amount = _whole_kronor(input_["amount"])
  if amount <= 0:
    return None
  liability_account = input_.get("liability_account") or "2992"
  is_bokslut = liability_account == "2991"
  expense_account = "6590" if is_bokslut else "6420"
  return {
    "kind": "audit_fee",
    "label": "Beräknat arvode för bokslut" if is_bokslut else "Beräknat arvode för revision",
    "description": f"Debet {expense_account}, kredit {liability_account}. Vänds vid faktura nästa år.",
    "amount": amount,
    "lines": [
      _line(expense_account, amount, _ZERO, "Beräknat bokslutarvode" if is_bokslut else "Beräknat revisionsarvode"),
      _line(liability_account, _ZERO, amount, "Beräknat arvode bokslut" if is_bokslut else "Beräknat arvode revision"),
    ],
    "reverses_on": _next_day_iso(input_["closing_date"]),
    "warnings": [],
  }


def _require_range(name: str, account: str, prefix: str) -> None:
  if re.fullmatch(prefix + r"[0-9]{2}", account) is None:
    raise ValueError(f"{name} must be in {prefix}xx range, got {account}")


def propose_manual_prepaid(input_: dict[str, Any]) -> AccrualProposal | None:
  """Debit 17xx, credit the expense account by the portion that belongs to the next year. `input_`: amount,
  expense_account, prepaid_account (17xx), description, closing_date."""
  prepaid, expense, description = input_["prepaid_account"], input_["expense_account"], input_["description"]
  _require_range("prepaidAccount", prepaid, "17")
  amount = _whole_kronor(input_["amount"])
  if amount <= 0:
    return None
  return {
    "kind": "manual_prepaid_expense",
    "label": f"Förutbetald kostnad: {description}",
    "description": f"Debet {prepaid}, kredit {expense}. Vänds vid årsskiftet.",
    "amount": amount,
    "lines": [
      _line(prepaid, amount, _ZERO, f"Förutbetald: {description}"),
      _line(expense, _ZERO, amount, f"Periodisering ut: {description}"),
    ],
    "reverses_on": _next_day_iso(input_["closing_date"]),
    "warnings": [],
  }


def propose_manual_accrued(input_: dict[str, Any]) -> AccrualProposal | None:
  """Debit the expense account, credit 29xx for the portion incurred but not yet invoiced. `input_`: amount,
  expense_account, accrued_account (29xx), description, closing_date."""
  accrued, expense, description = input_["accrued_account"], input_["expense_account"], input_["description"]
  _require_range("accruedAccount", accrued, "29")
  amount = _whole_kronor(input_["amount"])
  if amount <= 0:
    return None
  return {
    "kind": "manual_accrued_expense",
    "label": f"Upplupen kostnad: {description}",
    "description": f"Debet {expense}, kredit {accrued}. Vänds vid årsskiftet.",
    "amount": amount,
    "lines": [
      _line(expense, amount, _ZERO, f"Periodisering in: {description}"),
      _line(accrued, _ZERO, amount, f"Upplupen: {description}"),
    ],
    "reverses_on": _next_day_iso(input_["closing_date"]),
    "warnings": [],
  }


def propose_revenue_deferral(input_: dict[str, Any]) -> AccrualProposal | None:
  """Debit revenue, credit 29xx (2970 förutbetalda intäkter) for what a customer paid for the next year. `input_`:
  amount, revenue_account, deferred_account (29xx), description, closing_date."""
  deferred, revenue, description = input_["deferred_account"], input_["revenue_account"], input_["description"]
  _require_range("deferredAccount", deferred, "29")
  amount = _whole_kronor(input_["amount"])
  if amount <= 0:
    return None
  return {
    "kind": "deferred_revenue",
    "label": f"Förutbetald intäkt: {description}",
    "description": f"Debet {revenue}, kredit {deferred}. Vänds vid årsskiftet.",
    "amount": amount,
    "lines": [
      _line(revenue, amount, _ZERO, f"Periodisering intäkt ut: {description}"),
      _line(deferred, _ZERO, amount, f"Förutbetald intäkt: {description}"),
    ],
    "reverses_on": _next_day_iso(input_["closing_date"]),
    "warnings": [],
  }


def propose_accrued_interest(input_: dict[str, Any]) -> AccrualProposal | None:
  """propose_manual_accrued with the interest label (typically 8410 against 2960)."""
  base = propose_manual_accrued(input_)
  return None if base is None else {**base, "kind": "accrued_interest", "label": f"Upplupen ränta: {input_['description']}"}


def propose_accrued_utility(input_: dict[str, Any]) -> AccrualProposal | None:
  """propose_manual_accrued with the utility label (e.g. 5020 against 2990)."""
  base = propose_manual_accrued(input_)
  return None if base is None else {**base, "kind": "accrued_utility", "label": f"Upplupen förbrukning: {input_['description']}"}


async def build_accruals_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str, *, employee_detail: bool = False) -> AccrualsProposal:
  """The automatically detected accrual proposals for the wizard's preflight: the vacation-liability delta. The manual
  cards are added in the form and are not part of it. `employee_detail` as in assess_vacation_liability."""
  period = await repository.fiscal_period(session, company_id, fiscal_period_id)
  if period is None:
    raise ValueError("Fiscal period not found")
  vacation = await assess_vacation_liability(session, company_id, fiscal_period_id, closing_date=period.period_end, employee_detail=employee_detail)
  return {
    "fiscalPeriod": {"id": period.id, "name": period.name, "period_start": period.period_start, "period_end": period.period_end},
    "proposals": [vacation.proposal] if vacation.proposal else [],
    "notices": [vacation.notice] if vacation.notice else [],
  }
