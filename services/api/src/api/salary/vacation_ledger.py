"""Vacation balance ledger sync (port of src/lib/salary/vacation-ledger.ts, ported early by salary.api.01).

Keeps employee_vacation_balances (per employee, per vacation year) in step after every salary-run booking or
correction. RECOMPUTE, never increment: taken_days is re-derived from the BOOKED runs inside each open year's bounds
on every call, so a corrected run drops out of the sum. Days only; the SEK side stays derived.

NON-FATAL CONTRACT: callers log a warning on failure, a ledger bug never blocks a booking. Every statement runs in
its own savepoint (api.salary.rows.attempt), so a failed read or upsert leaves the caller's transaction usable.
"""

import math
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.js_json import js_stringify, to_js_value
from api.money import js_math_round
from api.salary.deviation_period import run_deviation_window
from api.salary.rows import DbResult, attempt, db_message, json_rows
from api.salary.vacation_category import _num, effective_vacation_as_of_date, split_vacation_taken
from api.salary.vacation_year import get_vacation_year_bounds, get_vacation_year_start


def _iso(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


async def get_vacation_year_basis(session: AsyncSession, company_id: Any) -> str:
  found = await attempt(session, "SELECT salary_vacation_year_basis FROM company_settings WHERE company_id = :c", {"c": company_id})
  basis = found.rows[0]["salary_vacation_year_basis"] if found.error is None and len(found.rows) == 1 else None
  return "statutory_apr_mar" if basis == "statutory_apr_mar" else "calendar"


OPENING_COLUMNS = (
  "employee_id, cutover_date, vacation_paid_days_remaining, vacation_days_taken_this_year, vacation_saved_days_by_year, "
  + "vacation_as_of_date, vacation_unpaid_days_remaining, vacation_advance_days_remaining, vacation_extra_paid_days_remaining"
)


async def ledger_run_rows(session: AsyncSession, company_id: Any, *, employee_ids: Sequence[str] | None = None, run_id: str | None = None) -> DbResult:
  """The payslips the ledger derives from, by id, each with its vacation lines and its run: every booked run's (only the
  given employees' when named), or one run's whatever its status."""
  scope = "sre.salary_run_id = CAST(CAST(:run AS text) AS uuid)" if run_id is not None else "r.status = 'booked'"
  params: dict[str, Any] = {"c": company_id} if run_id is None else {"c": company_id, "run": str(run_id)}
  if employee_ids is not None:
    scope += " AND sre.employee_id::text = ANY(CAST(:ids AS text[]))"
    params["ids"] = list(employee_ids)
  return await attempt(
    session,
    f"""
      SELECT sre.employee_id, sre.vacation_days_taken, sre.vacation_paid_days_per_day_off,
             coalesce((SELECT jsonb_agg(jsonb_build_object('item_type', li.item_type, 'quantity', li.quantity,
                       'vacation_category', li.vacation_category, 'vacation_saved_year', li.vacation_saved_year) ORDER BY li.ctid)
                       FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb) AS line_items,
             jsonb_build_object('id', r.id, 'payment_date', r.payment_date, 'period_year', r.period_year, 'period_month', r.period_month,
                                'status', r.status, 'deviation_period_start', r.deviation_period_start,
                                'deviation_period_end', r.deviation_period_end) AS salary_run
      FROM salary_run_employees sre JOIN salary_runs r ON r.id = sre.salary_run_id
      WHERE sre.company_id = :c AND {scope}
      ORDER BY sre.id
    """,
    params,
  )


def derive_vacation_ledger_row(
  *,
  basis: str,
  year_start: str,
  as_of_date: str,
  employee: Mapping[str, Any],
  opening: dict[str, Any] | None,
  seed_row: Mapping[str, Any] | None,
  booked_runs: Sequence[dict[str, Any]],
) -> dict[str, Any]:
  """One employee's ledger row for one vacation year, derived from the booked runs, the cutover opening balance and the
  year's seeds. Pure: the sync stores it, and the semesterlöneskuld valuation (vacation_liability_valuation) derives the
  same figures as of a date without writing.

  accrued_days is computed per `as_of_date`. `seed_row` is the stored row of the year, whose seeds (sparade dagar by
  origin year, forced payout days) carry over; None derives a row that does not exist yet, its sparade dagar seeded from
  that year's cutover opening balance, else from the legacy master field. `booked_runs` are the runs that count as
  taken: the sync passes every booked run, a valuation as of a date the ones it counts by then.

  A run belongs to the vacation year its avvikelseperiod ends in: the leave it deducts was taken there, and under
  previous_month that is the month before the pay month. A run whose window ended on or before the opening balance's
  as-of date is already inside the migrated balance and is skipped, or the days would be deducted twice.

  entitled_days is re-derived every time: the cutover opening balance is the migrated truth from the previous system and
  outranks recomputation for the year containing cutover_date; every other year gets Semesterlagen 7 § via
  compute_entitled_days."""
  year_end = get_vacation_year_bounds(year_start)["end"]
  cutover = opening if opening and year_start <= _iso(opening["cutover_date"]) < year_end else None
  opening_as_of = effective_vacation_as_of_date(opening) if opening else None
  previous_year = str(int(year_start[0:4]) - 1)

  # Chronological by the leave the run deducts, so a 'saved' line without an origin year takes the oldest saved year
  # first across runs.
  windowed = [(run_deviation_window(row["salary_run"]).end, row) for row in booked_runs if row.get("salary_run")]
  runs = [
    row
    for leave_end, row in sorted(windowed, key=lambda item: item[0])
    if year_start <= leave_end < year_end and not (opening_as_of and leave_end <= opening_as_of)
  ]

  if seed_row is not None:
    seed_saved = seed_row.get("saved_days") or {}
  elif cutover:
    seed_saved = cutover.get("vacation_saved_days_by_year") or {}
  elif _num(employee.get("vacation_days_saved")) > 0:
    # The legacy master field has no origin year: attributed to the year before (expires earlier, never later).
    seed_saved = {previous_year: employee["vacation_days_saved"]}
  else:
    seed_saved = {}

  def pool(column: str) -> float:
    return _num(cutover.get(column)) if cutover else 0.0

  # Days taken pre-cutover under the previous system are folded into BOTH entitled and taken, so entitled - taken still
  # equals the imported vacation_paid_days_remaining. Extra betalda belong to the same paid pool.
  opening_taken = pool("vacation_days_taken_this_year")
  days_per_year = _num(employee["vacation_days_per_year"])
  employment_start = _iso(employee["employment_start"])
  split = split_vacation_taken(runs, seed_saved, previous_year)
  return {
    "entitled_days": pool("vacation_paid_days_remaining") + pool("vacation_extra_paid_days_remaining") + opening_taken
    if cutover
    else compute_entitled_days(basis, year_start, days_per_year, employment_start),
    "accrued_days": _compute_accrued_days(basis, year_start, as_of_date, days_per_year, employment_start),
    "taken_days": split.paid + opening_taken,
    "saved_days": seed_saved,
    "forced_payout_days": (seed_row.get("forced_payout_days") or 0) if seed_row is not None else 0,
    # Pools seeded only by the cutover row: unpaid days never carry and förskott is a cutover-only grant.
    "unpaid_days": max(0.0, pool("vacation_unpaid_days_remaining") - split.unpaid),
    "advance_days": max(0.0, pool("vacation_advance_days_remaining") - split.advance),
    "saved_days_taken": split.saved_by_year,
  }


async def sync_vacation_ledger_for_employees(session: AsyncSession, company_id: Any, employee_ids: list[str], as_of: str | None = None) -> dict[str, Any]:
  """Recompute the OPEN ledger rows for the employees and lazy-seed the current vacation year's row where none
  exists. `as_of` exists for determinism in tests."""
  if not employee_ids:
    return {"ok": True}
  as_of_date = as_of or today_iso_stockholm()
  ids = [str(e) for e in employee_ids]
  try:
    basis = await get_vacation_year_basis(session, company_id)
    current_year_start = get_vacation_year_start(as_of_date, basis)

    employees = await attempt(
      session,
      "SELECT id, vacation_days_per_year, vacation_days_saved, vacation_rule, employment_start FROM employees "
      + "WHERE company_id = :c AND id::text = ANY(CAST(:ids AS text[]))",
      {"c": company_id, "ids": ids},
    )
    if employees.error is not None:
      return {"ok": False, "message": db_message(employees.error)}
    employee_by_id = {str(e["id"]): e for e in json_rows(employees)}

    openings = await attempt(
      session,
      f"SELECT {OPENING_COLUMNS} FROM employee_opening_balances WHERE company_id = :c AND employee_id::text = ANY(CAST(:ids AS text[]))",
      {"c": company_id, "ids": ids},
    )
    if openings.error is not None:
      return {"ok": False, "message": db_message(openings.error)}
    opening_by_employee = {str(o["employee_id"]): o for o in json_rows(openings)}

    ledger = await attempt(
      session,
      "SELECT id, employee_id, vacation_year_start, entitled_days, accrued_days, taken_days, saved_days, forced_payout_days, status, "
      + "unpaid_days, advance_days, saved_days_taken FROM employee_vacation_balances "
      + "WHERE company_id = :c AND status = 'open' AND employee_id::text = ANY(CAST(:ids AS text[])) ORDER BY ctid",
      {"c": company_id, "ids": ids},
    )
    if ledger.error is not None:
      return {"ok": False, "message": db_message(ledger.error)}
    open_rows = json_rows(ledger)

    booked_result = await ledger_run_rows(session, company_id, employee_ids=ids)
    if booked_result.error is not None:
      return {"ok": False, "message": db_message(booked_result.error)}
    booked = json_rows(booked_result)

    upserts: list[dict[str, Any]] = []
    for employee_id in ids:
      employee = employee_by_id.get(employee_id)
      if not employee:
        continue
      open_years = {_iso(r["vacation_year_start"]): r for r in open_rows if str(r["employee_id"]) == employee_id}
      # Every open year the employee has, and the current year lazily seeded on first touch.
      seeds: dict[str, dict[str, Any] | None] = {**open_years, **({} if current_year_start in open_years else {current_year_start: None})}
      for year_start, seed_row in seeds.items():
        derived = derive_vacation_ledger_row(
          basis=basis,
          year_start=year_start,
          as_of_date=as_of_date,
          employee=employee,
          opening=opening_by_employee.get(employee_id),
          seed_row=seed_row,
          booked_runs=[r for r in booked if str(r["employee_id"]) == employee_id],
        )
        upserts.append({"company_id": str(company_id), "employee_id": employee_id, "vacation_year_start": year_start, **derived, "status": "open"})

    if not upserts:
      return {"ok": True}

    keys = list(upserts[0])
    cols = ", ".join(keys)
    picks = ", ".join(f"v.{k}" for k in keys)
    updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in keys)
    written = await attempt(
      session,
      f"INSERT INTO employee_vacation_balances ({cols}) SELECT {picks} FROM jsonb_populate_recordset(NULL::public.employee_vacation_balances, "
      + f"CAST(:p AS jsonb)) WITH ORDINALITY AS v ORDER BY v.ordinality ON CONFLICT (company_id, employee_id, vacation_year_start) DO UPDATE SET {updates}",
      {"p": js_stringify(to_js_value(upserts))},
    )
    if written.error is not None:
      return {"ok": False, "message": db_message(written.error)}
    return {"ok": True}
  except Exception as err:
    from api.common.port_stub import PortStub

    if isinstance(err, PortStub):
      raise
    return {"ok": False, "message": str(err) or "ledger sync failed"}


def _whole_months_between(from_: str, to: str) -> int:
  months = (int(to[0:4]) - int(from_[0:4])) * 12 + (int(to[5:7]) - int(from_[5:7]))
  return months if months > 0 else 0


def _compute_accrued_days(basis: str, year_start: str, as_of_date: str, vacation_days_per_year: float, employment_start: str) -> float:
  """Intjänade dagar toward next year: only on the statutory basis, from the employment date, to half days."""
  if basis != "statutory_apr_mar":
    return 0
  bounds = get_vacation_year_bounds(year_start)
  if as_of_date < bounds["start"]:
    return 0
  if employment_start >= bounds["end"]:
    return 0
  earning_start = employment_start if employment_start > bounds["start"] else bounds["start"]
  effective_as_of = bounds["end"] if as_of_date >= bounds["end"] else as_of_date
  elapsed = _whole_months_between(earning_start, effective_as_of)
  return js_math_round(((elapsed / 12) * vacation_days_per_year) * 2) / 2


def _shift_year(iso: str, delta: int) -> str:
  return f"{int(iso[0:4]) + delta}{iso[4:]}"


def _days_between(from_: str, to: str) -> int:
  return (date.fromisoformat(to) - date.fromisoformat(from_)).days


def compute_entitled_days(basis: str, year_start: str, vacation_days_per_year: float, employment_start: str, employment_end: str | None = None) -> float:
  """Betalda semesterdagar for a semesterår per Semesterlagen 7 §: the paid days its intjänandeår earns.

  The intjänandeår (3 §) is the twelve months before the semesterår on the statutory basis; under sammanfallande
  intjänande- och semesterår (the calendar basis, a deviation 2 a § allows by kollektivavtal) it is the semesterår itself.
  7 § is not one an agreement may deviate from, so on either basis someone hired part-way through the intjänandeår earns
  proportionally fewer PAID days."""
  semester = get_vacation_year_bounds(year_start)
  if basis != "statutory_apr_mar":
    return paid_days_earned_in(semester["start"], semester["end"], vacation_days_per_year, employment_start, employment_end)
  return paid_days_earned_in(_shift_year(semester["start"], -1), semester["start"], vacation_days_per_year, employment_start, employment_end)


def paid_days_earned_in(start: str, end: str, vacation_days_per_year: float, employment_start: str, employment_end: str | None = None) -> float:
  """The paid semesterdagar an intjänandeår [start, end) earns (Semesterlagen 7 §): employed days / days of the year x
  semesterdagar, rounded up to a whole day. Unpaid full-day absence is not subtracted (no source), which can only
  overstate the entitlement."""
  if employment_start >= end or (employment_end and employment_end < start):
    return 0
  total = _days_between(start, end)
  if total <= 0:
    return vacation_days_per_year
  employed_from = max(employment_start, start)
  employed_to = min(add_days_iso(employment_end, 1), end) if employment_end else end
  quota = (_days_between(employed_from, employed_to) / total) * vacation_days_per_year
  return min(vacation_days_per_year, math.ceil(quota))
