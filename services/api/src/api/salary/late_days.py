"""Late days: register days a later salary run settles (port of src/lib/salary/late-days.ts, ported early by
salary.delta.01).

A row in salary_absence_days or salary_worked_days is read by the run whose avvikelseperiod holds its date
(api.salary.deviation_period). A day that becomes known after that run was paid or its arbetsgivardeklaration filed
cannot go there any more: its pay is out, and frånvarouppgifter are filed only with a period's first declaration
(Skatteverket, Teknisk beskrivning 1.1.18.2, 9.3). A day nobody deducted affected no pay then; it affects the pay that
deducts it, and "Frånvaro ska redovisas samma redovisningsperiod som ersättningen som påverkas av frånvaron redovisas"
(TB 1.1.18.2, 5.6; lag 2024:1300 2-3 §§).

So the day is registered on its real date and carried to the next run that is not yet paid or declared
(carried_to_run_id). That run deducts or pays it like one of its own days, shows the dates on the payslip and puts its
frånvarouppgifter in its own AGI. A rättelsekörning of the paid run stays the path for an error found before payout
and AGI.

A correction run is never where a late day goes by default: its original's pay went out in full. It takes late days
only when named, only for absence, only while its period's AGI is not at Skatteverket (correction_period_filed), and
only when the paid run carried a deduction typed by hand for the employee (paid_run_has_hand_deduction): the correction
replaces that line with the registered days.

The frånvarouppgift follows a deduction. Hourly pay has none to make, so a late VAB or parental day of an hourly
employee is refused rather than reported in a later period.

The one reading rule, used by the calculation, the AGI and the payslip: a run reads the rows inside its window that
are carried nowhere, and every row carried to it or to a run it corrects. A row carried elsewhere is never read by a
window. When a day may be carried, and to which run, is the register lock's (api.salary.register_locks).
"""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Annotated, Any

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.dates import add_days_iso
from api.common.zod import ZString, uuid
from api.salary.agi.reporting_period import agi_reporting_period
from api.tax import service as tax_service
from api.tax.agi_filed import AGI_RECEIPT_STATUSES

# The later run that takes late days: the same request field on every register write door.
type CarriedToRunIdSchema = Annotated[
  ZString,
  uuid(),
  Field(
    description=(
      "For days on dates a paid, booked or declared salary run already read, or a monthly-paid employee's absence between two runs' windows "
      + "behind one (late days): the next ordinary salary run that is neither paid nor declared, a draft with the employee on it. It deducts or "
      + "pays them, shows them on the payslip and reports them in its AGI. A correction draft is taken only when named, and only while its "
      + "period's AGI is not filed. Other days ignore it."
    )
  ),
]


def run_is_settled(run: Mapping[str, Any]) -> bool:
  """A run whose pay is out (paid, booked, or booked and since corrected) or whose AGI is filed."""
  return run["status"] in ("paid", "booked", "corrected") or bool(run.get("agi_submitted_at"))


# agi_declarations states in which the period's declaration is at Skatteverket: awaiting signature in Mina sidor, or
# filed with a receipt.
_AGI_AT_SKATTEVERKET_STATUSES = ("pending_signature", *AGI_RECEIPT_STATUSES)


async def correction_period_filed(session: AsyncSession, company_id: Any, run: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """Whether the period a correction run declares already has its first declaration at Skatteverket: a run in the chain
  it corrects carries a receipt, the period's declaration awaits signature or is filed, or its AGI deadline is marked
  done. The correction's AGI is then a rättelse, which takes no added frånvarouppgift (TB 1.1.18.2, 9.3).
  `{"ok": True, "filed"}` or `{"ok": False, "message"}`."""
  seen: set[str] = set()
  current: Mapping[str, Any] | None = run
  while current is not None and current["id"] not in seen:
    if current.get("agi_submitted_at"):
      return {"ok": True, "filed": True}
    seen.add(current["id"])
    corrected_id = current.get("corrects_run_id")
    current = next((r for r in runs if r["id"] == corrected_id), None) if corrected_id else None
  period = agi_reporting_period(dict(run))
  declaration = await attempt(
    session,
    "SELECT status FROM agi_declarations WHERE company_id = :c AND period_year = :y AND period_month = :m",
    {"c": company_id, "y": period.period_year, "m": period.period_month},
  )
  if declaration.error is not None:
    return {"ok": False, "message": db_message(declaration.error)}
  deadline = await attempt(
    session,
    "SELECT is_completed FROM deadlines WHERE company_id = :c AND tax_deadline_type = 'arbetsgivardeklaration' AND tax_period = :p AND dismissed_at IS NULL",
    {"c": company_id, "p": f"{period.period_year}-{period.period_month:02d}"},
  )
  if deadline.error is not None:
    return {"ok": False, "message": db_message(deadline.error)}
  status = declaration.rows[0]["status"] if declaration.rows else None
  deadline_done = any(row["is_completed"] is True for row in deadline.rows)
  return {"ok": True, "filed": status in _AGI_AT_SKATTEVERKET_STATUSES or deadline_done}


# Manual line types that lower the gross pay: the ways a deduction for missed days is typed by hand on a payslip.
_HAND_DEDUCTION_ITEM_TYPES = ("gross_deduction_other", "correction")


def is_hand_deduction_line(line: Mapping[str, Any]) -> bool:
  """A payslip line that is a deduction typed by hand: a negative Bruttolöneavdrag or Korrigering that no förmån or
  recurring line wrote."""
  amount = line.get("amount")
  return (
    line.get("item_type") in _HAND_DEDUCTION_ITEM_TYPES
    and amount is not None
    and amount < 0
    and not line.get("source_benefit_id")
    and not line.get("source_recurring_line_id")
  )


async def paid_run_has_hand_deduction(session: AsyncSession, company_id: Any, paid_run_id: str, employee_id: str) -> dict[str, Any]:
  """Whether the paid run a correction replaces carried a deduction typed by hand on the employee's payslip: the one
  case a correction takes late days for. `{"ok": True, "found"}` or `{"ok": False, "message"}`."""
  result = await attempt(
    session,
    "SELECT li.item_type, li.amount, li.source_benefit_id, li.source_recurring_line_id FROM salary_run_employees sre "
    + "JOIN salary_line_items li ON li.salary_run_employee_id = sre.id WHERE sre.company_id = :c "
    + "AND sre.salary_run_id = CAST(CAST(:r AS text) AS uuid) AND sre.employee_id = CAST(CAST(:e AS text) AS uuid)",
    {"c": company_id, "r": paid_run_id, "e": employee_id},
  )
  if result.error is not None:
    return {"ok": False, "message": db_message(result.error)}
  return {"ok": True, "found": any(is_hand_deduction_line(line) for line in result.rows)}


# The absence types the AGI reports as frånvarouppgifter (lag 2024:1300 2 §).
FRANVARO_ABSENCE_TYPES: tuple[str, ...] = ("vab", "parental")

# Absence types the calendar convention (long_leave = calendar_after_five_workdays, api.salary.calendar_leave) prices
# from an episode's full length within one window. A late day of these types cannot join an episode there.
CALENDAR_PRICED_ABSENCE_TYPES: tuple[str, ...] = ("parental", "unpaid_leave", "sick")

# Longest correction chain followed before the data is treated as broken.
_MAX_CHAIN_DEPTH = 50


async def late_day_reader_run_ids(session: AsyncSession, company_id: Any, run: Mapping[str, Any]) -> list[str]:
  """The run ids whose carried rows `run` reads: the run itself, then every run it corrects, nearest first. An
  ordinary run answers without a query."""
  run_id = str(run["id"])
  ids = [run_id]
  corrects = run.get("corrects_run_id")
  next_ = str(corrects) if corrects else None
  while next_:
    if next_ in ids or len(ids) > _MAX_CHAIN_DEPTH:
      raise RuntimeError(f"salary run {run_id}: the chain of corrected runs does not end")
    result = await attempt(
      session, "SELECT id, corrects_run_id FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": next_, "c": company_id}
    )
    if result.error is not None:
      raise RuntimeError(f"Failed to load corrected salary run: {db_message(result.error)}")
    if not result.rows:
      raise RuntimeError(f"salary run {run_id}: corrected run {next_} not found")
    ids.append(next_)
    corrects = result.rows[0]["corrects_run_id"]
    next_ = str(corrects) if corrects else None
  return ids


async def late_days_carried_to(session: AsyncSession, company_id: Any, employee_id: str, run_ids: Sequence[str]) -> dict[str, Any]:
  """The dates of an employee's days carried to any of `run_ids`, in both registers, sorted. That run is their only
  reader: it cannot drop the employee while they are there. `{"ok": True, "dates"}` or `{"ok": False, "message"}`."""
  if not run_ids:
    return {"ok": True, "dates": []}
  where = "company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid) AND carried_to_run_id = ANY(CAST(CAST(:runs AS text[]) AS uuid[]))"
  result = await attempt(
    session,
    f"SELECT absence_date AS d FROM salary_absence_days WHERE {where} UNION SELECT work_date AS d FROM salary_worked_days WHERE {where} ORDER BY d",
    {"c": company_id, "e": employee_id, "runs": [str(r) for r in run_ids]},
  )
  if result.error is not None:
    return {"ok": False, "message": db_message(result.error)}
  return {"ok": True, "dates": [pg_row(row)["d"] for row in result.rows]}


async def run_of_payslip(session: AsyncSession, company_id: Any, salary_run_employee_id: str | None) -> str | None:
  """The ordinary run a payslip (salary_run_employees.id) belongs to: the run the user works in, which takes the late
  days registered from its calendar. None for a correction's payslip (a correction takes late days only when named on
  purpose), without a payslip, or when it cannot be read."""
  if not salary_run_employee_id:
    return None
  result = await attempt(
    session,
    "SELECT sre.salary_run_id, r.corrects_run_id FROM salary_run_employees sre LEFT JOIN salary_runs r ON r.id = sre.salary_run_id "
    + "WHERE sre.id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c",
    {"id": salary_run_employee_id, "c": company_id},
  )
  if result.error is not None or not result.rows:
    return None
  payslip = result.rows[0]
  return None if payslip["corrects_run_id"] else str(payslip["salary_run_id"])


def register_row_read_by_run(row: Mapping[str, Any], reader_run_ids: Sequence[str], in_window: bool) -> bool:
  """Whether a register row belongs to the run whose reader ids are given: a carried row only to the run it is carried
  to, any other row to the run whose window holds its date (`in_window`)."""
  carried = row.get("carried_to_run_id")
  if carried:
    return str(carried) in reader_run_ids
  return in_window


def _is_workday(iso: str) -> bool:
  return date.fromisoformat(iso).weekday() < 5 and not tax_service.is_swedish_holiday_iso(iso)


def describe_late_dates(dates: Sequence[str]) -> str:
  """Dates as the payslip prints them: consecutive days as one span, where a weekend or a public holiday in between
  does not break it ("2026-10-12 till 2026-10-30", "2026-10-05, 2026-10-07")."""
  spans: list[list[str]] = []
  for day in sorted(set(dates)):
    if spans:
      last = spans[-1]
      between = add_days_iso(last[1], 1)
      while between < day and not _is_workday(between):
        between = add_days_iso(between, 1)
      if between >= day:
        last[1] = day
        continue
    spans.append([day, day])
  return ", ".join(start if start == end else f"{start} till {end}" for start, end in spans)


def late_days_suffix(late_dates: Sequence[str], all_late: bool) -> str:
  """The words a payslip line gets when some of its days come from an earlier period. `all_late`: every day of the
  line is a late day."""
  if not late_dates:
    return ""
  return f", {'' if all_late else 'varav '}från tidigare period: {describe_late_dates(late_dates)}"
