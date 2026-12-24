"""Vacation balance ledger sync (port of src/lib/salary/vacation-ledger.ts, ported early by salary.api.01).

Keeps employee_vacation_balances (per employee, per vacation year) in step after every salary-run booking or
correction. RECOMPUTE, never increment: taken_days is re-derived from the BOOKED runs inside each open year's bounds
on every call, so a corrected run drops out of the sum. Days only; the SEK side stays derived.

NON-FATAL CONTRACT: callers log a warning on failure, a ledger bug never blocks a booking. Every statement runs in
its own savepoint (api.salary.rows.attempt), so a failed read or upsert leaves the caller's transaction usable.
"""

import math
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.js_json import js_stringify, to_js_value
from api.money import js_math_round
from api.salary.deviation_period import run_deviation_window
from api.salary.rows import attempt, db_message, json_rows
from api.salary.vacation_category import _num, effective_vacation_as_of_date, split_vacation_taken
from api.salary.vacation_year import get_vacation_year_bounds, get_vacation_year_start


def _iso(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


async def get_vacation_year_basis(session: AsyncSession, company_id: Any) -> str:
  found = await attempt(session, "SELECT salary_vacation_year_basis FROM company_settings WHERE company_id = :c", {"c": company_id})
  basis = found.rows[0]["salary_vacation_year_basis"] if found.error is None and len(found.rows) == 1 else None
  return "statutory_apr_mar" if basis == "statutory_apr_mar" else "calendar"


def _or0(value: Any) -> float:
  """`value || 0` on a number column."""
  return _num(value)


async def sync_vacation_ledger_for_employees(session: AsyncSession, company_id: Any, employee_ids: list[str], as_of: str | None = None) -> dict[str, Any]:
  """Recompute the OPEN ledger rows for the employees and lazy-seed the current vacation year's row where none
  exists. `as_of` exists for determinism in tests."""
  if not employee_ids:
    return {"ok": True}
  as_of_date = as_of or datetime.now(UTC).date().isoformat()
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
      "SELECT employee_id, cutover_date, vacation_paid_days_remaining, vacation_days_taken_this_year, vacation_saved_days_by_year, "
      + "vacation_as_of_date, vacation_unpaid_days_remaining, vacation_advance_days_remaining, vacation_extra_paid_days_remaining "
      + "FROM employee_opening_balances WHERE company_id = :c AND employee_id::text = ANY(CAST(:ids AS text[]))",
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

    booked_result = await attempt(
      session,
      """
        SELECT sre.employee_id, sre.vacation_days_taken,
               coalesce((SELECT jsonb_agg(jsonb_build_object('item_type', li.item_type, 'quantity', li.quantity,
                         'vacation_category', li.vacation_category, 'vacation_saved_year', li.vacation_saved_year) ORDER BY li.ctid)
                         FROM salary_line_items li WHERE li.salary_run_employee_id = sre.id), '[]'::jsonb) AS line_items,
               jsonb_build_object('period_year', r.period_year, 'period_month', r.period_month, 'status', r.status,
                                  'deviation_period_start', r.deviation_period_start, 'deviation_period_end', r.deviation_period_end) AS salary_run
        FROM salary_run_employees sre JOIN salary_runs r ON r.id = sre.salary_run_id
        WHERE sre.company_id = :c AND r.status = 'booked' AND sre.employee_id::text = ANY(CAST(:ids AS text[]))
        ORDER BY sre.created_at, sre.ctid
      """,
      {"c": company_id, "ids": ids},
    )
    if booked_result.error is not None:
      return {"ok": False, "message": db_message(booked_result.error)}
    # Chronological by the leave the run deducts (a stable sort, as Array.prototype.sort is).
    booked = sorted(
      (r for r in json_rows(booked_result) if (r.get("salary_run") or {}).get("status") == "booked"),
      key=lambda r: run_deviation_window(r["salary_run"]).end,
    )

    def booked_in_year(employee_id: str, year_start: str) -> list[dict[str, Any]]:
      """The booked runs counting toward `year_start`: the year their avvikelseperiod ends in, skipping runs already
      inside the migrated opening balance."""
      bounds = get_vacation_year_bounds(year_start)
      opening = opening_by_employee.get(employee_id)
      opening_as_of = effective_vacation_as_of_date(opening) if opening else None
      rows = []
      for row in booked:
        if str(row["employee_id"]) != employee_id:
          continue
        leave_end = run_deviation_window(row["salary_run"]).end
        if leave_end < bounds["start"] or leave_end >= bounds["end"]:
          continue
        if opening_as_of and leave_end <= opening_as_of:
          continue
        rows.append(row)
      return rows

    upserts: list[dict[str, Any]] = []
    for employee_id in ids:
      employee = employee_by_id.get(employee_id)
      if not employee:
        continue
      opening = opening_by_employee.get(employee_id)
      employment_start = _iso(employee["employment_start"])

      def cutover_in_year(year_start: str, opening: dict[str, Any] | None = opening) -> bool:
        if not opening:
          return False
        cutover = _iso(opening["cutover_date"])
        return cutover >= year_start and cutover < get_vacation_year_bounds(year_start)["end"]

      rows_for_employee = [r for r in open_rows if str(r["employee_id"]) == employee_id]
      has_current_year_row = any(_iso(r["vacation_year_start"]) == current_year_start for r in rows_for_employee)

      for row in rows_for_employee:
        year_start = _iso(row["vacation_year_start"])
        cutover = opening if cutover_in_year(year_start) and opening else None
        opening_taken = _or0(cutover.get("vacation_days_taken_this_year")) if cutover else 0.0
        seed_saved = row.get("saved_days") or {}
        split = split_vacation_taken(booked_in_year(employee_id, year_start), seed_saved, str(int(year_start[0:4]) - 1))
        upserts.append(
          {
            "company_id": str(company_id),
            "employee_id": employee_id,
            "vacation_year_start": year_start,
            "entitled_days": (
              _or0(cutover.get("vacation_paid_days_remaining")) + _or0(cutover.get("vacation_extra_paid_days_remaining")) + opening_taken
              if cutover
              else compute_entitled_days(basis, year_start, _num(employee["vacation_days_per_year"]), employment_start)
            ),
            "accrued_days": _compute_accrued_days(basis, year_start, as_of_date, _num(employee["vacation_days_per_year"]), employment_start),
            "taken_days": split.paid + opening_taken,
            "saved_days": seed_saved,
            "forced_payout_days": row.get("forced_payout_days") if row.get("forced_payout_days") is not None else 0,
            "status": "open",
            "unpaid_days": max(0.0, (_or0(cutover.get("vacation_unpaid_days_remaining")) if cutover else 0.0) - split.unpaid),
            "advance_days": max(0.0, (_or0(cutover.get("vacation_advance_days_remaining")) if cutover else 0.0) - split.advance),
            "saved_days_taken": split.saved_by_year,
          }
        )

      if not has_current_year_row:
        cutover_in_this_year = cutover_in_year(current_year_start)
        if cutover_in_this_year and opening:
          saved_days: dict[str, Any] = opening.get("vacation_saved_days_by_year") or {}
        elif _or0(employee.get("vacation_days_saved")) > 0:
          # The legacy master field has no origin year: attributed to the year before (expires earlier, never later).
          saved_days = {str(int(current_year_start[0:4]) - 1): employee["vacation_days_saved"]}
        else:
          saved_days = {}
        cutover = opening if cutover_in_this_year and opening else None
        seed_opening_taken = _or0(cutover.get("vacation_days_taken_this_year")) if cutover else 0.0
        split = split_vacation_taken(booked_in_year(employee_id, current_year_start), saved_days, str(int(current_year_start[0:4]) - 1))
        upserts.append(
          {
            "company_id": str(company_id),
            "employee_id": employee_id,
            "vacation_year_start": current_year_start,
            "entitled_days": (
              _or0(cutover.get("vacation_paid_days_remaining")) + _or0(cutover.get("vacation_extra_paid_days_remaining")) + seed_opening_taken
              if cutover
              else compute_entitled_days(basis, current_year_start, _num(employee["vacation_days_per_year"]), employment_start)
            ),
            "accrued_days": _compute_accrued_days(basis, current_year_start, as_of_date, _num(employee["vacation_days_per_year"]), employment_start),
            "taken_days": split.paid + seed_opening_taken,
            "saved_days": saved_days,
            "forced_payout_days": 0,
            "status": "open",
            "unpaid_days": max(0.0, (_or0(cutover.get("vacation_unpaid_days_remaining")) if cutover else 0.0) - split.unpaid),
            "advance_days": max(0.0, (_or0(cutover.get("vacation_advance_days_remaining")) if cutover else 0.0) - split.advance),
            "saved_days_taken": split.saved_by_year,
          }
        )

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


def compute_entitled_days(basis: str, year_start: str, vacation_days_per_year: float, employment_start: str) -> float:
  """Betalda semesterdagar per Semesterlagen 7 § on the statutory basis (rounded UP), the flat entitlement otherwise."""
  if basis != "statutory_apr_mar":
    return vacation_days_per_year
  semester = get_vacation_year_bounds(year_start)
  return paid_days_earned_in(_shift_year(semester["start"], -1), semester["start"], vacation_days_per_year, employment_start)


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
