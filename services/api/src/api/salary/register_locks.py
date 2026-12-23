"""Register locks: which salary run reads a register day, and whether a write may touch it (port of
src/lib/salary/register-locks.ts at the f55bc8614 pin).

A row in salary_absence_days or salary_worked_days is read by one run: the run it is carried to (carried_to_run_id, a
late day, api.salary.late_days) or else the run whose avvikelseperiod (NULL = the pay month) holds its date. A run in
review, approved, paid or booked has consumed what it reads, so the registers refuse a write with
SALARY_REGISTER_DATES_LOCKED_BY_RUN, before any write and in dry runs too.

Draft runs never lock: they recalculate on demand. A corrected original never locks the days already registered: its
correction run reads them in its place. Its pay went out, though, so a new day in its window is a late day like one
under any paid run, for an employee it paid; for one added to the correction the day is the correction's own.

The ways out, by what read the day:
  - a run in review or approved, neither paid nor declared: revert it to draft and register the day there;
  - a run that is paid, booked or has its AGI filed, for a day not registered yet: a late day, registered on its real
    date with carried_to_run_id naming the next ordinary run that is neither paid nor declared, which must be a draft
    with the employee on it, paid the same way (monthly or hourly) as in the period the day belongs to. A correction
    draft takes late days only when named and while its period's AGI is not at Skatteverket;
  - no run, for an absence day between two windows behind a paid or declared run, in a pay month a settled run paid the
    employee a monthly salary: a late day of that run, the same way (_gap_period_run);
  - a day already registered that a paid or declared run read: it is part of what was paid and is not rewritten. A
    difference is settled on the next payslip.

assert_register_dates_unlocked / assert_register_range_unlocked (and the find_* lookups they use) are the b0b481b9d
lock, which api.salary.worked_days and the worked-hours routes still call; their own delta chunks move them to
plan_register_upsert / check_register_range_delete, and these go with them.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.zod import safe_parse
from api.salary.calculation_policy import SalaryCalculationPolicySchema
from api.salary.deviation_period import DateWindow, run_deviation_window
from api.salary.late_days import (
  CALENDAR_PRICED_ABSENCE_TYPES,
  FRANVARO_ABSENCE_TYPES,
  correction_period_filed,
  describe_late_dates,
  paid_run_has_hand_deduction,
  run_is_settled,
)

REGISTER_LOCKING_RUN_STATUSES = ("review", "approved", "paid", "booked")
SALARY_REGISTER_DATES_LOCKED_BY_RUN = "SALARY_REGISTER_DATES_LOCKED_BY_RUN"
SALARY_REGISTER_LATE_DAY_REFUSED = "SALARY_REGISTER_LATE_DAY_REFUSED"

# Why a run holds the dates: calculated or approved, neither paid nor declared (revert it to draft); already
# registered, and a paid or declared run read it; not registered yet, on a date a paid or declared run read (carry it
# to the next run).
type RegisterLockReason = Literal["run_not_settled", "read_by_settled_run", "late_day_needs_later_run"]

# Why late days cannot be carried to the named run (each is worded in register_refusal_message_sv).
type LateDayRefusalReason = Literal[
  "not_found",
  "not_draft",
  "not_later",
  "not_next",
  "correction_period_filed",
  "correction_without_hand_deduction",
  "employee_not_on_run",
  "calendar_long_leave",
  "hourly_pay",
  "pay_type_changed",
  "not_paid_then",
]

type RegisterKind = Literal["absence", "worked"]

# A salary_runs row as _load_company_runs reads it.
type _Run = dict[str, Any]

_STATUS_SV = {
  "draft": "utkast",
  "review": "beräknad",
  "approved": "godkänd",
  "paid": "utbetald",
  "booked": "bokförd",
  "corrected": "rättad",
}


def _run_label_sv(run: Mapping[str, Any], door: Literal["dashboard", "api"]) -> str:
  """ "2026-10 (bokförd)"; an API caller also gets the run's id to act on."""
  period = f"{run.get('period_year')}-{str(run.get('period_month')).zfill(2)}"
  raw_status = run.get("status")
  status = _STATUS_SV.get(raw_status, raw_status) if isinstance(raw_status, str) else None
  run_id = run.get("salary_run_id") if door == "api" and isinstance(run.get("salary_run_id"), str) else None
  parts = [p for p in (status, run_id) if p]
  return f"{period} ({', '.join(parts)})" if parts else period


def _dates_sv(dates: Any) -> str:
  return describe_late_dates(dates if isinstance(dates, list) else [])


def register_refusal_message_sv(code: str, details: Mapping[str, Any] | None, door: Literal["dashboard", "api"]) -> str | None:
  """The Swedish sentence for a register refusal, naming the run and the dates and saying the way out. `door` decides
  how the late-day way is put: the dashboard registers a day from the next run's payslip, an API caller names the run
  in carried_to_run_id. None for any other code, or details without the fields."""
  if not details:
    return None
  if code == SALARY_REGISTER_DATES_LOCKED_BY_RUN and isinstance(details.get("salary_run_id"), str):
    run = _run_label_sv(details, door)
    dates = _dates_sv(details.get("locked_dates"))
    if details.get("reason") == "late_day_needs_later_run":
      later = details.get("later_salary_run")
      where = f"nästa lönekörning, {_run_label_sv(later, door)}" if later else "nästa lönekörning, som inte är skapad än"
      how = "Registrera dem i kalendern på lönebeskedet i den körningen." if door == "dashboard" else "Ange den körningens id i carried_to_run_id."
      return (
        f"Dagarna {dates} hör till lönekörning {run}, som redan är utbetald eller deklarerad. "
        + f"En sent känd dag registreras på sitt riktiga datum och dras i {where}, som också redovisar frånvaron i sin arbetsgivardeklaration. {how}"
      )
    if details.get("reason") == "read_by_settled_run":
      return (
        f"Dagarna {dates} är redan registrerade och ingår i lönekörning {run}, som är utbetald eller deklarerad. "
        + "De ändras inte i efterhand: reglera en skillnad med en egen rad på nästa lönebesked."
      )
    return f"Dagarna {dates} ingår i lönekörning {run}, som redan har räknat dem. Återställ den till utkast och registrera dagarna där."
  if code == SALARY_REGISTER_LATE_DAY_REFUSED and isinstance(details.get("reason"), str):
    return _late_day_message_sv(details, door)
  return None


def _late_day_message_sv(details: Mapping[str, Any], door: Literal["dashboard", "api"]) -> str | None:
  dates = _dates_sv(details.get("late_dates"))
  named, later, period_run = details.get("salary_run"), details.get("later_salary_run"), details.get("period_salary_run")
  run = f"lönekörning {_run_label_sv(named, door)}" if named else "lönekörningen"
  run_capital = run[0].upper() + run[1:]
  drawn_in = (
    f"Dagarna {dates} dras i lönekörning {_run_label_sv(later, door)}."
    if later
    else f"Dagarna {dates} dras i nästa ordinarie lönekörning, som inte är skapad än."
  )
  match details["reason"]:
    case "not_found":
      return "Lönekörningen som de sena dagarna skulle knytas till finns inte i företaget."
    case "not_draft":
      return f"Sena dagar knyts till nästa lönekörning medan den är ett utkast, och {run} är inte det. Återställ den till utkast först."
    case "not_later":
      return f"{run_capital} kommer inte efter dagarna {dates}. En sen dag dras i en senare körning."
    case "not_next":
      if later:
        return (
          f"Dagarna {dates} dras i lönekörning {_run_label_sv(later, door)}, den första senare körningen med den anställde som varken är utbetald "
          + "eller deklarerad. Knyt dem till den, eller lägg först till den anställde på en tidigare körning som ska dra dem."
        )
      return f"Dagarna {dates} dras i nästa lönekörning med den anställde som varken är utbetald eller deklarerad."
    case "employee_not_on_run":
      return f"Den anställde finns inte på {run}. Lägg till den anställde på körningen först."
    case "calendar_long_leave":
      return (
        f"Företaget drar lång frånvaro per kalenderdag. Föräldraledighet, tjänstledighet och sjukdagar från en tidigare period ({dates}) "
        + "kan då inte räknas i en senare körning: lägg in avdraget som en egen rad på lönebeskedet."
      )
    case "hourly_pay":
      return (
        f"Den anställde har timlön, så VAB och föräldraledighet {dates} drar inget från lönen i en senare körning. "
        + "Frånvaron påverkade lönen i perioden då den var, och frånvarouppgiften hör inte till en senare arbetsgivardeklaration."
      )
    case "correction_period_filed":
      return (
        f"{run_capital} rättar en period vars arbetsgivardeklaration redan finns hos Skatteverket, "
        + "och en rättelse kan inte ta emot nya frånvarouppgifter. "
        + drawn_in
      )
    case "correction_without_hand_deduction":
      return (
        f"{run_capital} är en rättelse. En rättelse tar bara emot sen frånvaro, och bara för att ersätta "
        + "ett avdrag för den som skrevs in för hand på den anställdes lönebesked i den utbetalda körningen. "
        + drawn_in
      )
    case "pay_type_changed":
      period = f"lönekörning {_run_label_sv(period_run, door)}" if period_run else "perioden de hör till"
      return (
        f"Den anställde hade en annan lönetyp (månadslön eller timlön) i {period} än på {run}. "
        + f"Dagarna {dates} kan då inte räknas om i en senare körning: lägg in skillnaden som en egen rad på lönebeskedet."
      )
    case "not_paid_then":
      period = f"lönekörning {_run_label_sv(period_run, door)}" if period_run else "lönekörningen som dagarna hör till"
      return f"Den anställde fick ingen lön i {period}, så det finns inget utbetalt för dagarna {dates} att dra av i efterhand."
  return None


@dataclass(slots=True)
class RegisterUpsertPlan:
  """What an upsert stores. `carried_to`: per target date, the run it is carried to, or None (read by its window).
  `carried_reader_run_ids`: draft runs that read some of the target days through a carry; their calculation for the
  employee is cleared with the write."""

  carried_to: dict[str, str | None] = field(default_factory=dict)
  carried_reader_run_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Gap:
  """An absence day between two windows: the settled run of its pay month, and every settled version of that month."""

  run: _Run
  versions: list[_Run]


@dataclass(frozen=True, slots=True)
class _Refusal:
  run: _Run
  date: str
  reason: RegisterLockReason


def _internal(message: str) -> dict[str, Any]:
  return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": message}}


def _period_key(run: _Run) -> tuple[int, int]:
  return run["period_year"], run["period_month"]


def _ref_of(run: _Run) -> dict[str, Any]:
  return {"salary_run_id": run["id"], "status": run["status"], "period_year": run["period_year"], "period_month": run["period_month"]}


def _holds(run: _Run, day: str) -> bool:
  window = run_deviation_window(run)
  return window.start <= day <= window.end


async def _load_company_runs(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """Every run of the company by period: `{"runs"}` or `{"error"}`."""
  result = await attempt(
    session,
    "SELECT id, status, period_year, period_month, payment_date, deviation_period_start, deviation_period_end, agi_submitted_at, corrects_run_id "
    + "FROM salary_runs WHERE company_id = :c",
    {"c": company_id},
  )
  if result.error is not None:
    return {"error": db_message(result.error)}
  return {"runs": sorted((pg_row(r) for r in result.rows), key=_period_key)}


def _run_by_id(runs: list[_Run], run_id: str | None) -> _Run | None:
  return next((r for r in runs if r["id"] == run_id), None)


def _window_locking_run(runs: list[_Run], day: str) -> _Run | None:
  """The earliest run in a locking status whose window holds the date: the run that read it."""
  return next((run for run in runs if run["status"] in REGISTER_LOCKING_RUN_STATUSES and _holds(run, day)), None)


def _live_carried_reader(runs: list[_Run], run_id: str) -> _Run | None:
  """The run that reads the rows carried to `run_id` now: the run itself, or the correction that replaced it. None for
  a corrected run without a correction."""
  seen: set[str] = set()
  run = _run_by_id(runs, run_id)
  while run is not None and run["status"] == "corrected":
    corrected_id = run["id"]
    seen.add(corrected_id)
    run = next((r for r in runs if r["corrects_run_id"] == corrected_id and r["id"] not in seen), None)
  return run


def _next_unsettled_run(runs: list[_Run], day: str, on_roster: set[str]) -> _Run | None:
  """Where a late day goes: the first later ordinary run that is neither paid nor declared, a draft with the employee
  on it (`on_roster`: the runs with the employee's payslip). Failing that, the first such run with the employee (to
  revert to draft), then the first draft (to add the employee to), so a refusal still names a way. Never a correction."""
  later = sorted(
    (run for run in runs if not run["corrects_run_id"] and not run_is_settled(run) and run_deviation_window(run).start > day),
    key=lambda run: (run_deviation_window(run).start, *_period_key(run)),
  )
  for wanted in (
    lambda run: run["status"] == "draft" and run["id"] in on_roster,
    lambda run: run["id"] in on_roster,
    lambda run: run["status"] == "draft",
  ):
    found = next((run for run in later if wanted(run)), None)
    if found is not None:
      return found
  return later[0] if later else None


def _corrected_window_runs(runs: list[_Run], day: str) -> list[_Run]:
  """The corrected runs whose window holds the day: the paid versions of its period."""
  return [run for run in runs if run["status"] == "corrected" and _holds(run, day)]


def _chain_depth(runs: list[_Run], run: _Run) -> int:
  """How many runs a run corrects, through its chain: the later version is the deeper one."""
  seen = {run["id"]}
  depth = 0
  parent_id = run["corrects_run_id"]
  while parent_id and parent_id not in seen:
    seen.add(parent_id)
    depth += 1
    parent = _run_by_id(runs, parent_id)
    parent_id = parent["corrects_run_id"] if parent is not None else None
  return depth


def _latest_version(runs: list[_Run], versions: list[_Run]) -> _Run:
  # max() keeps the first of equals, as the TS's strict reduce does.
  return max(versions, key=lambda run: _chain_depth(runs, run))


def _new_day_window_run(runs: list[_Run], day: str, paid_by_corrected: set[str]) -> _Run | None:
  """The run that decides a new day: the run in a locking status whose window holds it, or, when that run is under
  correction, the last corrected version that paid the employee (`paid_by_corrected`): that pay went out, so the day is
  a late day of a later run. An employee no version paid has the day read by the correction."""
  live = _window_locking_run(runs, day)
  # An ordinary run that reads the window decides it; only a correction defers to the version it replaces.
  if live is not None and (run_is_settled(live) or not live["corrects_run_id"]):
    return live
  paid = [run for run in _corrected_window_runs(runs, day) if run["id"] in paid_by_corrected]
  return _latest_version(runs, paid) if paid else live


def _gap_period_run(runs: list[_Run], day: str) -> _Gap | None:
  """The run whose pay an absence day between two windows belongs to, or None. After a switch from previous_month to
  same_month, October's run read September and November's read November: once November is settled no run reads October
  any more, while October's monthly salary went out in full. Such a day belongs to the settled run of its own pay month
  (its last version), and the caller makes it a late day of the next run when that run paid the employee a monthly
  salary.

  None, and the day stays as before, when a window holds the day, when no settled run comes after it, when no settled
  run paid its pay month, and when that run's own window does not end before the day."""
  settled = [run for run in runs if run_is_settled(run)]
  if not any(not run["corrects_run_id"] and run_deviation_window(run).start > day for run in settled):
    return None
  year, month = int(day[0:4]), int(day[5:7])
  paid = [run for run in settled if _period_key(run) == (year, month)]
  if not paid:
    return None
  period_run = _latest_version(runs, paid)
  if run_deviation_window(period_run).end >= day:
    return None
  if any(_holds(run, day) for run in runs):
    return None
  return _Gap(run=period_run, versions=paid)


def _slip_pay_type(slip: dict[str, Any] | None) -> str | None:
  """The pay type a payslip was priced on: its own, else the employee's."""
  if slip is None:
    return None
  return slip["salary_type"] if slip["salary_type"] is not None else slip["employee_salary_type"]


def _lock_failure(refusals: list[_Refusal], runs: list[_Run], on_roster: set[str]) -> dict[str, Any] | None:
  """The lock to report for a set of refusals: the earliest run by period, with every date it holds for the first
  reason found for it."""
  if not refusals:
    return None
  first = min(refusals, key=lambda r: (*_period_key(r.run), r.date))
  locked_dates = sorted({r.date for r in refusals if r.run["id"] == first.run["id"] and r.reason == first.reason})
  window = run_deviation_window(first.run)
  lock: dict[str, Any] = {
    **_ref_of(first.run),
    "deviation_period_start": window.start,
    "deviation_period_end": window.end,
    "locked_dates": locked_dates,
    "settled": run_is_settled(first.run),
    "reason": first.reason,
  }
  if first.reason == "late_day_needs_later_run":
    following = _next_unsettled_run(runs, locked_dates[-1], on_roster)
    lock["later_salary_run"] = _ref_of(following) if following is not None else None
  return {"ok": False, "code": SALARY_REGISTER_DATES_LOCKED_BY_RUN, "details": lock}


def _row_refusal(runs: list[_Run], row: dict[str, Any]) -> _Refusal | None:
  """The lock a registered row is under: its carry's live reader, or its window's run."""
  carried = row["carried_to_run_id"]
  run = _live_carried_reader(runs, carried) if carried else _window_locking_run(runs, row["date"])
  if run is None or run["status"] not in REGISTER_LOCKING_RUN_STATUSES:
    return None
  return _Refusal(run, row["date"], "read_by_settled_run" if run_is_settled(run) else "run_not_settled")


_REGISTER_TABLES: dict[str, tuple[str, str]] = {"absence": ("salary_absence_days", "absence_date"), "worked": ("salary_worked_days", "work_date")}


async def _load_register_rows(
  session: AsyncSession, company_id: Any, *, kind: RegisterKind, employee_id: str, absence_type: str | None, where: str, params: dict[str, Any]
) -> dict[str, Any]:
  """The registered rows matching `where` over the date column `d`, with their carry: `{"rows"}` or `{"error"}`."""
  table, column = _REGISTER_TABLES[kind]
  sql = f"SELECT {column} AS date, carried_to_run_id FROM {table} WHERE company_id = :c AND employee_id = CAST(CAST(:e AS text) AS uuid) AND " + where.replace(
    "{d}", column
  )
  bound = {"c": company_id, "e": employee_id, **params}
  if kind == "absence" and absence_type:
    sql += " AND absence_type = :type"
    bound["type"] = absence_type
  result = await attempt(session, f"{sql} ORDER BY {column}", bound)
  if result.error is not None:
    return {"error": db_message(result.error)}
  return {"rows": [pg_row(r) for r in result.rows]}


async def _load_payslips(session: AsyncSession, company_id: Any, employee_id: str, run_ids: Sequence[str]) -> dict[str, Any]:
  """The employee's payslips on the given runs, by run id, with the pay types: `{"slips"}` or `{"error"}`."""
  if not run_ids:
    return {"slips": {}}
  result = await attempt(
    session,
    "SELECT sre.salary_run_id, sre.salary_type, e.salary_type AS employee_salary_type FROM salary_run_employees sre "
    + "LEFT JOIN employees e ON e.id = sre.employee_id WHERE sre.company_id = :c AND sre.employee_id = CAST(CAST(:e AS text) AS uuid) "
    + "AND sre.salary_run_id = ANY(CAST(CAST(:runs AS text[]) AS uuid[]))",
    {"c": company_id, "e": employee_id, "runs": list(run_ids)},
  )
  if result.error is not None:
    return {"error": db_message(result.error)}
  rows = [pg_row(r) for r in result.rows]
  return {"slips": {row["salary_run_id"]: row for row in rows}}


async def _check_later_run(
  session: AsyncSession,
  company_id: Any,
  runs: list[_Run],
  *,
  kind: RegisterKind,
  employee_id: str,
  carried_to_run_id: str,
  late_dates: list[str],
  period_runs: dict[str, _Run],
  payslips: dict[str, dict[str, Any]],
  absence_type: str | None,
) -> dict[str, Any] | None:
  """Whether the run named for the late days can take them: a draft of the company, later than every late day, with the
  employee on it, paying the employee the same way as the period each day belongs to. An ordinary run must be the run
  _next_unsettled_run names. A correction draft is taken for absence when named, while its period's AGI is not at
  Skatteverket and the paid run it replaces carried a deduction typed by hand for the employee. `period_runs`: per late
  day, the run that read it."""
  target = _run_by_id(runs, carried_to_run_id)
  last_date = late_dates[-1]
  on_roster = set(payslips)

  def invalid(reason: LateDayRefusalReason, **extra: _Run | None) -> dict[str, Any]:
    details: dict[str, Any] = {"carried_to_run_id": carried_to_run_id, "reason": reason, "late_dates": late_dates}
    if target is not None:
      details["salary_run"] = _ref_of(target)
    if "later_run" in extra:
      details["later_salary_run"] = _ref_of(extra["later_run"]) if extra["later_run"] is not None else None
    if extra.get("period_run") is not None:
      details["period_salary_run"] = _ref_of(extra["period_run"])  # type: ignore[arg-type]
    return {"ok": False, "code": SALARY_REGISTER_LATE_DAY_REFUSED, "details": details}

  if target is None:
    return invalid("not_found")
  if target["status"] != "draft":
    # A paid, declared or corrected run takes no late day at all, and cannot go back to draft: name the run that does.
    if run_is_settled(target):
      return invalid("not_next", later_run=_next_unsettled_run(runs, last_date, on_roster))
    return invalid("not_draft")
  if run_deviation_window(target).start <= last_date:
    return invalid("not_later")
  if target["corrects_run_id"]:
    # The opt-in for a deduction already typed by hand into the paid run: absence only, never into a rättelse.
    later_run = _next_unsettled_run(runs, last_date, on_roster)
    if kind != "absence":
      return invalid("correction_without_hand_deduction", later_run=later_run)
    filed = await correction_period_filed(session, company_id, target, runs)
    if not filed["ok"]:
      return _internal(filed["message"])
    if filed["filed"]:
      return invalid("correction_period_filed", later_run=later_run)
    hand = await paid_run_has_hand_deduction(session, company_id, target["corrects_run_id"], employee_id)
    if not hand["ok"]:
      return _internal(hand["message"])
    if not hand["found"]:
      return invalid("correction_without_hand_deduction", later_run=later_run)
  else:
    for day in late_dates:
      following = _next_unsettled_run(runs, day, on_roster)
      if following is None or following["id"] != target["id"]:
        return invalid("not_next", later_run=following)
  payslip = payslips.get(target["id"])
  if payslip is None:
    return invalid("employee_not_on_run")
  # The employee's own pay type, as the calculation prices it, else the payslip's.
  pay_type = payslip["employee_salary_type"] if payslip["employee_salary_type"] is not None else payslip["salary_type"]

  # What a late day settles is what its own period paid: a full monthly salary to deduct from, or hours never paid.
  # Priced under the other pay type, a late sick day would pay sjuklön on top of a full salary, or deduct from one never paid.
  for run_id in dict.fromkeys(run["id"] for run in period_runs.values()):
    period_run = _run_by_id(runs, run_id)
    slip = payslips.get(run_id)
    if slip is None:
      # Hours nobody paid are owed; absence from pay nobody paid settles nothing.
      if kind == "absence":
        return invalid("not_paid_then", period_run=period_run)
      continue
    if slip["salary_type"] and pay_type and slip["salary_type"] != pay_type:
      return invalid("pay_type_changed", period_run=period_run)

  # Hourly pay deducts nothing for a VAB or parental day: the frånvarouppgift of a late one has no later period.
  if absence_type in FRANVARO_ABSENCE_TYPES and pay_type == "hourly":
    return invalid("hourly_pay")

  # The calendar convention prices an episode from its full length within one window: a late day of a type it prices
  # cannot join one. Refused here so the day is not registered for a calculation that would refuse it.
  if absence_type in CALENDAR_PRICED_ABSENCE_TYPES:
    settings = await attempt(session, "SELECT salary_calculation_policy FROM company_settings WHERE company_id = :c", {"c": company_id})
    if settings.error is not None:
      return _internal(db_message(settings.error))
    stored = settings.rows[0]["salary_calculation_policy"] if settings.rows else None
    policy = safe_parse(SalaryCalculationPolicySchema, {} if stored is None else stored)
    if policy.success and policy.data.long_leave == "calendar_after_five_workdays":
      return invalid("calendar_long_leave")
  return None


async def plan_register_upsert(
  session: AsyncSession,
  company_id: Any,
  *,
  kind: RegisterKind,
  employee_id: str,
  dates: Sequence[str],
  absence_type: str | None = None,
  carried_to_run_id: str | None = None,
) -> dict[str, Any]:
  """Decide what an upsert of the given days stores (`{"ok": True, "plan": RegisterUpsertPlan}`), or the failure that
  refuses it. A day already registered keeps its carry; a new day on a date a paid or declared run read is a late day
  and needs `carried_to_run_id`; every other day is read by its window. `carried_to_run_id` changes nothing but late
  days, so a door that knows the run the user works in may always pass it. `absence_type`: absence only, whose natural
  key is (employee, date, type). An empty date list never queries."""
  days = sorted(set(dates))
  plan = RegisterUpsertPlan()
  if not days:
    return {"ok": True, "plan": plan}

  loaded = await _load_company_runs(session, company_id)
  if "error" in loaded:
    return _internal(loaded["error"])
  runs: list[_Run] = loaded["runs"]

  existing = await _load_register_rows(
    session,
    company_id,
    kind=kind,
    employee_id=employee_id,
    absence_type=absence_type,
    where="{d} = ANY(CAST(CAST(:days AS text[]) AS date[]))",
    params={"days": days},
  )
  if "error" in existing:
    return _internal(existing["error"])
  existing_by_date = {row["date"]: row for row in existing["rows"]}

  # The corrected runs holding a new day, and which of them paid the employee.
  corrected_ids = {run["id"] for day in days if day not in existing_by_date for run in _corrected_window_runs(runs, day)}
  corrected_slips = await _load_payslips(session, company_id, employee_id, sorted(corrected_ids))
  if "error" in corrected_slips:
    return _internal(corrected_slips["error"])
  paid_by_corrected = set(corrected_slips["slips"])

  refusals: list[_Refusal] = []
  # Per late day, the run that read it: its payslip says what was paid.
  period_runs: dict[str, _Run] = {}
  readers: dict[str, None] = {}
  # Absence days between two windows (_gap_period_run), decided once the payslips are read.
  gap_days: dict[str, _Gap] = {}
  for day in days:
    row = existing_by_date.get(day)
    if row is not None:
      refusal = _row_refusal(runs, row)
      if refusal is not None:
        refusals.append(refusal)
        continue
      carried = row["carried_to_run_id"]
      # A day registered between the windows before the run after them settled is read by no run: naming a later run
      # carries it there.
      gap = _gap_period_run(runs, day) if not carried and kind == "absence" and carried_to_run_id else None
      if gap is not None:
        gap_days[day] = gap
        continue
      plan.carried_to[day] = carried
      reader = _live_carried_reader(runs, carried) if carried else None
      if reader is not None:
        readers[reader["id"]] = None
      continue
    run = _new_day_window_run(runs, day, paid_by_corrected)
    if run is None:
      gap = _gap_period_run(runs, day) if kind == "absence" else None
      if gap is not None:
        gap_days[day] = gap
      else:
        plan.carried_to[day] = None
      continue
    if not run_is_settled(run):
      refusals.append(_Refusal(run, day, "run_not_settled"))
      continue
    if not carried_to_run_id:
      refusals.append(_Refusal(run, day, "late_day_needs_later_run"))
      continue
    period_runs[day] = run

  # Where late days go depends on whose payslips the runs hold: read the employee's on every run that could take them
  # and on those that read them.
  payslips: dict[str, dict[str, Any]] = {}
  if period_runs or gap_days or any(r.reason == "late_day_needs_later_run" for r in refusals):
    ids = {run["id"] for run in runs if not run_is_settled(run)}
    ids |= {run["id"] for run in period_runs.values()}
    ids |= {version["id"] for gap in gap_days.values() for version in gap.versions}
    loaded_slips = await _load_payslips(session, company_id, employee_id, sorted(ids))
    if "error" in loaded_slips:
      return _internal(loaded_slips["error"])
    payslips = loaded_slips["slips"]

  # A day between the windows is late only when its pay month paid the employee a monthly salary: that is what the
  # day's absence should have reduced. Hourly pay, or no payslip then, leaves it as before. A settled correction that
  # left off an employee an earlier version paid monthly paid them nothing to deduct from: the day is then a late day of
  # the correction, which _check_later_run refuses (not_paid_then).
  for day, gap in gap_days.items():
    slip = payslips.get(gap.run["id"])
    if slip is not None:
      paid_monthly = _slip_pay_type(slip) == "monthly"
    else:
      paid_monthly = any(_slip_pay_type(payslips.get(version["id"])) == "monthly" for version in gap.versions)
    if not paid_monthly:
      plan.carried_to[day] = None
      continue
    if not carried_to_run_id:
      refusals.append(_Refusal(gap.run, day, "late_day_needs_later_run"))
      continue
    period_runs[day] = gap.run
  late_dates = sorted(period_runs)

  locked = _lock_failure(refusals, runs, set(payslips))
  if locked is not None:
    return locked

  if late_dates and carried_to_run_id:
    refused = await _check_later_run(
      session,
      company_id,
      runs,
      kind=kind,
      employee_id=employee_id,
      carried_to_run_id=carried_to_run_id,
      late_dates=late_dates,
      period_runs=period_runs,
      payslips=payslips,
      absence_type=absence_type if kind == "absence" else None,
    )
    if refused is not None:
      return refused
    for day in late_dates:
      plan.carried_to[day] = carried_to_run_id
    readers[carried_to_run_id] = None

  plan.carried_reader_run_ids = list(readers)
  return {"ok": True, "plan": plan}


async def check_register_range_delete(
  session: AsyncSession, company_id: Any, *, kind: RegisterKind, employee_id: str, from_: str, to: str, absence_type: str | None = None
) -> dict[str, Any]:
  """Whether a range delete may remove the rows it reaches: refused when a run in a locking status reads any of them,
  through a carry or through its window. Judged by the rows, so a range with nothing registered on a locked date deletes
  nothing and is not refused. `{"ok": True, "carried_reader_run_ids"}` or the failure."""
  loaded_rows = await _load_register_rows(
    session,
    company_id,
    kind=kind,
    employee_id=employee_id,
    absence_type=absence_type,
    where="{d} >= CAST(CAST(:f AS text) AS date) AND {d} <= CAST(CAST(:t AS text) AS date)",
    params={"f": from_, "t": to},
  )
  if "error" in loaded_rows:
    return _internal(loaded_rows["error"])
  if not loaded_rows["rows"]:
    return {"ok": True, "carried_reader_run_ids": []}

  loaded = await _load_company_runs(session, company_id)
  if "error" in loaded:
    return _internal(loaded["error"])
  runs: list[_Run] = loaded["runs"]

  refusals: list[_Refusal] = []
  readers: dict[str, None] = {}
  for row in loaded_rows["rows"]:
    refusal = _row_refusal(runs, row)
    if refusal is not None:
      refusals.append(refusal)
      continue
    reader = _live_carried_reader(runs, row["carried_to_run_id"]) if row["carried_to_run_id"] else None
    if reader is not None:
      readers[reader["id"]] = None
  locked = _lock_failure(refusals, runs, set())
  if locked is not None:
    return locked
  return {"ok": True, "carried_reader_run_ids": list(readers)}


# ── the b0b481b9d lock (worked days) ────────────────────────────────────────────────────────────────────────────────


def _dates_between(start: str, end: str) -> list[str]:
  """Every ISO date in [start, end], inclusive."""
  try:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
  except ValueError:
    return []
  if s > e:
    return []
  return [(s + timedelta(days=i)).isoformat() for i in range((e - s).days + 1)]


async def _find_lock(session: AsyncSession, company_id: Any, pick: Callable[[DateWindow], list[str]]) -> dict[str, Any]:
  """`{"ok": True, "lock": <lock> | None}` or `{"ok": False, "code": "INTERNAL_ERROR", "details": {"message"}}`: the
  earliest locking run whose window holds a picked date."""
  result = await attempt(
    session,
    "SELECT id, status, period_year, period_month, deviation_period_start, deviation_period_end FROM salary_runs "
    + "WHERE company_id = :c AND status IN ('review', 'approved', 'paid', 'booked')",
    {"c": company_id},
  )
  if result.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(result.error)}}
  runs = [pg_row(r) for r in result.rows]
  runs = [r for r in runs if r["status"] in REGISTER_LOCKING_RUN_STATUSES]
  runs.sort(key=lambda r: (r["period_year"], r["period_month"]))
  for run in runs:
    window = run_deviation_window(run)
    locked = sorted(set(pick(window)))
    if not locked:
      continue
    return {
      "ok": True,
      "lock": {
        "salary_run_id": run["id"],
        "status": run["status"],
        "period_year": run["period_year"],
        "period_month": run["period_month"],
        "deviation_period_start": window.start,
        "deviation_period_end": window.end,
        "locked_dates": locked,
      },
    }
  return {"ok": True, "lock": None}


async def find_run_locking_dates(session: AsyncSession, company_id: Any, dates: Sequence[str]) -> dict[str, Any]:
  """The run (if any) whose window contains one or more of `dates`. An empty list never queries."""
  if not dates:
    return {"ok": True, "lock": None}
  return await _find_lock(session, company_id, lambda w: [d for d in dates if w.start <= d <= w.end])


async def find_run_locking_range(session: AsyncSession, company_id: Any, from_: str, to: str) -> dict[str, Any]:
  """The run (if any) whose window overlaps [from, to]; locked_dates is the overlap, per day."""
  return await _find_lock(session, company_id, lambda w: _dates_between(max(from_, w.start), min(to, w.end)))


def _to_failure(result: dict[str, Any]) -> dict[str, Any] | None:
  if not result["ok"]:
    return result
  if result["lock"] is None:
    return None
  return {"ok": False, "code": SALARY_REGISTER_DATES_LOCKED_BY_RUN, "details": result["lock"]}


async def assert_register_dates_unlocked(session: AsyncSession, company_id: Any, dates: Sequence[str]) -> dict[str, Any] | None:
  """The failure to hand back for a write targeting explicit dates, or None when it may proceed."""
  return _to_failure(await find_run_locking_dates(session, company_id, dates))


async def assert_register_range_unlocked(session: AsyncSession, company_id: Any, from_: str, to: str) -> dict[str, Any] | None:
  """The failure to hand back for a write targeting a date range, or None when it may proceed."""
  return _to_failure(await find_run_locking_range(session, company_id, from_, to))
