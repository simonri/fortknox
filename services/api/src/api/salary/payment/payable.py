"""What a salary run pays out to each employee: the payable amount (port of src/lib/salary/payment/payable.ts, ported
early by salary.delta.02). One rule for every path that moves the net pay (the bank payments, the pain.001 and
Bankgirot LB files and their bank list), mirrored by the database function salary_run_payable_amounts.

An ordinary run pays the effective net, rounded to öre.

A correction run (rättelsekörning) carries the corrected run's roster and line items at full amounts: right for the
payslip and the booking, wrong for the money. Its net pay has already left, so each employee is paid only the
difference between the corrected effective net and what the chain of runs it replaces already paid:

  paid_before(e) = max(0, effective net of e on each earlier run of the chain)
  payable(e)     = effective net of e on the correction - paid_before(e)

The chain is the corrected run, the run that one corrected, and so on to the first ordinary run. The maximum over the
chain, not just the corrected run's net: an earlier correction that lowered an employee's net paid nothing back, so the
employee still holds the higher amount. An employee new on the correction gets the full net.

A negative payable is an overpayment: never paid and never deducted automatically; the employee is left out and named
with the amount. An employee on the chain but no longer on the correction is overpaid by everything paid before.

Amounts are the doubles the TS held (`amount` too), rounded with roundOre.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.money import round_ore_double
from api.parties.collation import sv_key
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.rows import attempt, json_row, json_rows
from sqlalchemy.ext.asyncio import AsyncSession

# Corrections of corrections deeper than this are refused as a broken chain rather than walked forever.
_MAX_CHAIN_DEPTH = 50

# A correction that raises nobody's net: nothing for a payment to pay.
CORRECTION_NOTHING_TO_PAY_SV = "Rättelsen ger ingen skillnad att betala ut jämfört med den tidigare körningen."

# The muted line a correction's payment shows, Swedish for the file warnings.
CORRECTION_DIFFERENCE_ONLY_SV = "Rättelse: endast skillnaden mot den tidigare körningen betalas ut."


@dataclass(frozen=True, slots=True)
class PaidBeforeEntry:
  amount: float
  # The employee's name as the chain's roster names it, for an employee no longer on the correction.
  name: str


@dataclass(frozen=True, slots=True)
class CorrectionPaidBefore:
  """The chain a correction replaces, read once per payment path. None for an ordinary run."""

  corrects_run_id: str
  # Every run of the chain, the corrected run first.
  chain_run_ids: list[str]
  by_employee: dict[str, PaidBeforeEntry]


class CorrectionChainError(Exception):
  """The chain a correction replaces cannot be read as one: refused rather than guessed."""


@dataclass(frozen=True, slots=True)
class LoadPaidBeforeResult:
  paid_before: CorrectionPaidBefore | None = None
  error: Exception | None = None

  @property
  def ok(self) -> bool:
    return self.error is None


def effective_net_ore(row: Mapping[str, Any]) -> float:
  """The effective net rounded to öre: what an ordinary run pays."""
  return round_ore_double(effective_net_payout_double(row))


def payable_amount(row: Mapping[str, Any], employee_id: str, paid_before: CorrectionPaidBefore | None) -> float:
  """The amount a run pays one employee before the "> 0" filter every payment path applies: negative when a
  correction's employee was overpaid."""
  net = effective_net_ore(row)
  if paid_before is None:
    return net
  entry = paid_before.by_employee.get(employee_id)
  return round_ore_double(net - (entry.amount if entry else 0))


def paid_before_from_chain(rows: Iterable[Mapping[str, Any]]) -> dict[str, PaidBeforeEntry]:
  """What the chain paid each employee: the largest effective net (never below 0) on any of its runs."""
  by_employee: dict[str, PaidBeforeEntry] = {}
  for row in rows:
    net = max(0.0, effective_net_ore(row))
    current = by_employee.get(row["employee_id"])
    if current is None or net > current.amount:
      by_employee[row["employee_id"]] = PaidBeforeEntry(amount=net, name=row["name"] or (current.name if current else ""))
  return by_employee


async def overpaid_employees(
  rows: Sequence[Mapping[str, Any]], paid_before: CorrectionPaidBefore | None, session: AsyncSession | None = None
) -> list[dict[str, Any]]:
  """The employees a correction overpaid as `{employee_id, name, amount}`, sorted by name (localeCompare 'sv'): those on
  the run whose payable is negative, and those the chain paid who are no longer on the run."""
  if paid_before is None:
    return []
  on_run = {row["employee_id"] for row in rows}
  overpaid: list[dict[str, Any]] = []
  for row in rows:
    payable = payable_amount(row, row["employee_id"], paid_before)
    if payable < 0:
      overpaid.append({"employee_id": row["employee_id"], "name": row["name"], "amount": round_ore_double(-payable)})
  for employee_id, entry in paid_before.by_employee.items():
    if employee_id not in on_run and entry.amount > 0:
      overpaid.append({"employee_id": employee_id, "name": entry.name, "amount": entry.amount})
  if len(overpaid) < 2:
    return overpaid
  key = await sv_key((o["name"] for o in overpaid), session)
  return sorted(overpaid, key=lambda o: (key(o["name"]), o["employee_id"]))


async def load_correction_paid_before(session: AsyncSession, company_id: Any, run: Mapping[str, Any]) -> LoadPaidBeforeResult:
  """What the chain a correction run replaces already paid. An ordinary run (no corrects_run_id) reads nothing."""
  corrects_run_id = run.get("corrects_run_id")
  if not corrects_run_id:
    return LoadPaidBeforeResult()

  run_id = str(run["id"])
  chain_run_ids: list[str] = []
  current: str | None = str(corrects_run_id)
  while current:
    if current in chain_run_ids or current == run_id or len(chain_run_ids) >= _MAX_CHAIN_DEPTH:
      return LoadPaidBeforeResult(error=CorrectionChainError(f"salary run {run_id}: the chain of corrected runs does not end"))
    result = await attempt(
      session, "SELECT id, corrects_run_id FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": current, "c": company_id}
    )
    if result.error is not None:
      return LoadPaidBeforeResult(error=result.error)
    # A corrected run that cannot be read is no reason to pay the full net: refuse rather than guess.
    if result.first is None:
      return LoadPaidBeforeResult(error=CorrectionChainError(f"salary run {run_id}: corrected run {current} not found"))
    chain_run_ids.append(current)
    next_id = json_row(result.first)["corrects_run_id"]
    current = str(next_id) if next_id else None

  roster = await attempt(
    session,
    "SELECT sre.employee_id, sre.net_salary, sre.tax_withheld, sre.tax_withheld_override, e.first_name, e.last_name "
    + "FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.salary_run_id = ANY(CAST(:ids AS uuid[])) AND sre.company_id = :c ORDER BY sre.id",
    {"ids": chain_run_ids, "c": company_id},
  )
  if roster.error is not None:
    return LoadPaidBeforeResult(error=roster.error)
  by_employee = paid_before_from_chain(
    {**row, "employee_id": str(row["employee_id"]), "name": f"{row['first_name'] or ''} {row['last_name'] or ''}".strip()} for row in json_rows(roster)
  )
  return LoadPaidBeforeResult(paid_before=CorrectionPaidBefore(corrects_run_id=str(corrects_run_id), chain_run_ids=chain_run_ids, by_employee=by_employee))


def overpaid_sentence_sv(overpaid: Sequence[Mapping[str, Any]], format_amount: Callable[[float], str]) -> str | None:
  """The one Swedish sentence naming every overpaid employee and amount, for the payment file warnings. It makes no
  claim about deducting the amount from a later salary: that is the person's to handle."""
  if not overpaid:
    return None
  names = ", ".join(f"{o['name'] or o['employee_id']} ({format_amount(o['amount'])})" for o in overpaid)
  return f"Enligt rättelsen har {names} fått för mycket utbetalt; det ingår inte i betalningen och dras inte av automatiskt, " + "så hantera det separat."
