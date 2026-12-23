"""Semesterberedning + semesterårsavslut (port of src/lib/salary/semesterberedning.ts; dayValueSek was ported early by
salary.api.04).

ONE workflow, two phases on the same year boundary:

  Beredning (days): per employee, roll the closing year's balances into the next vacation year. Only days above the
  20-day must-take floor are saveable (Semesterlagen 18 §); saved days expire after 5 years and move to
  forced_payout_days (paid out as semesterersättning via a normal salary run, never booked here). Untaken days at or
  below the floor are FLAGGED for manual handling, not auto-saved.

  Årsavslut (SEK): reconcile the day-valued semesterlöneskuld against the BOOKED 2920/2940 balances (per-run accruals
  never relieve 2920 when vacation is taken, so drift accumulates by design) and post ONE adjustment verifikation via
  the bookkeeping engine when |drift| > 1 kr.

Day valuation (BFNAR 2016:10 per-employee, simplified and shown in the review report before anything commits):
  sammalöneregeln (monthly): monthly/dailyDivisor per day off, over the paid days it uses, + monthly x tillägg
  procentregeln (monthly)  : monthly x 12 x rate / entitled days
  procentregeln (hourly)   : hourly x hours_per_week x 52 x rate / entitled
Avgifter on the liability use per-employee age tiers at the settlement year (born <= 1937 exempt, fyllt 67 vid årets
ingång 10.21%, otherwise 31.42%), matching the rates the per-run accruals booked on 2940. The temporary youth discount
is deliberately NOT provisioned (payment-month- and cap-dependent, expires Sep 2027): the full rate is the prudent
target (ÅRL försiktighetsprincipen), so youth accruals show a top-up drift.

The frozen report is stored on vacation_year_closures (BFL 7 kap: it is the underlag for the adjustment entry). The
UNIQUE (company_id, vacation_year_start) makes replays a clean conflict. Computed on the TS's doubles; the adjustment
lines reach the engine as Decimals.
"""

import math
import re
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE
from api.common.js_json import js_key_order, js_to_number
from api.money import from_double, round_ore_double, sum_ore, to_double
from api.public_v1 import service as public_v1
from api.reports import service as reports
from api.salary.calculation_policy import VacationDayValue
from api.salary.personnummer import calculate_age_at_year_start, decrypt_personnummer
from api.salary.rows import attempt, db_message, insert_returning, json_rows, sqlstate, update_returning, upsert_many_returning
from api.salary.vacation_category import day_before, remaining_saved_days
from api.salary.vacation_ledger import get_vacation_year_basis, sync_vacation_ledger_for_employees
from api.salary.vacation_net_days import paid_days_per_day_off
from api.salary.vacation_pay_rate import resolve_vacation_pay_rate
from api.salary.vacation_year import get_vacation_year_bounds
from api.salary.work_schedule import daily_divisor, degree_adjusted_monthly_salary

STANDARD_AVGIFTER_RATE = 0.3142
# Ålderspensionsavgift only, for fyllt 67 vid årets ingång (SAL 2 kap).
REDUCED_AVGIFTER_RATE = 0.1021
# Applies to payment years >= 2026; every close this module can run settles 2026 or later, so the pre-2026 66-year
# threshold never applies.
REDUCED_AVGIFT_AGE = 67
# Book an adjustment only beyond this drift (öre noise is not a bokslut post).
DRIFT_TOLERANCE_SEK = 1
# 4,6 % of the månadslön per paid day: 25 paid days are 115 % of a month whatever the week looks like.
PERCENT_4_6_DAY_SHARE = 0.046

_ROSTER_COLUMNS = (
  "id, first_name, last_name, personnummer, vacation_rule, vacation_days_per_year, vacation_pay_rate, semestertillagg_rate, "
  + "salary_type, monthly_salary, employment_degree, hourly_rate, hours_per_week, workdays_per_week, employment_start, employment_end"
)
_LEDGER_COLUMNS = (
  "id, employee_id, vacation_year_start, entitled_days, accrued_days, taken_days, saved_days, forced_payout_days, status, "
  + "unpaid_days, advance_days, saved_days_taken"
)
_LEADING_INT = re.compile(r"[+-]?[0-9]+")


def day_value_sek(emp: dict[str, Any], day_value_policy: VacationDayValue = "daily_divisor") -> float:
  """The simplified BFNAR 2016:10 value of one paid vacation day (the unit the ledger counts) in SEK, shared by the year-close, the MCP vacation-balance
  tool and the v1 vacation-balance route, so all three agree on the semesterlöneskuld estimate and a kollektivavtal
  semesterlön rate (employees.vacation_pay_rate) reaches every one of them.

  `emp` carries the DayValueEmployee fields: vacation_rule, vacation_days_per_year, vacation_pay_rate, salary_type,
  monthly_salary, employment_degree, hourly_rate, hours_per_week, workdays_per_week and optionally
  semestertillagg_rate (sammalöneregeln tillägg per day; absent or null = statutory 0.43 %). `day_value_policy` is the
  company's vacation_day_value convention; it only changes the sammalöneregeln dagslön."""
  rate = resolve_vacation_pay_rate(emp["vacation_days_per_year"], emp.get("vacation_pay_rate"))
  days_per_year = max(to_double(emp["vacation_days_per_year"]), 1)
  if emp["salary_type"] == "hourly":
    hours_per_week = emp.get("hours_per_week")
    annual_basis = to_double(emp.get("hourly_rate") or 0) * (40 if hours_per_week is None else to_double(hours_per_week)) * 52
    return round_ore_double((annual_basis * rate) / days_per_year)
  # monthly_salary is the full-time salary; a part-timer's vacation day is worth a day of the pay they actually earn.
  monthly = degree_adjusted_monthly_salary(emp.get("monthly_salary"), emp.get("employment_degree"))
  if emp["vacation_rule"] == "sammaloneregeln":
    # Dagslön + semestertillägg per paid day at the employee's configured rate (many CBAs use 0.8 %); the statutory
    # floor 0.43 % when absent. The salary runs per day off, and on a short week a day off uses more than one paid day,
    # so the dagslön is spread over the paid days it covers. The tillägg is per paid day (Semesterlagen 16 a §).
    tillagg = emp.get("semestertillagg_rate")
    tillagg = 0.0043 if tillagg is None else to_double(tillagg)
    if day_value_policy == "percent_4_6":
      return round_ore_double(monthly * PERCENT_4_6_DAY_SHARE + monthly * tillagg)
    per_day_off = paid_days_per_day_off(to_double(emp["vacation_days_per_year"]), emp.get("workdays_per_week"))
    return round_ore_double(monthly / daily_divisor(emp.get("workdays_per_week")) / per_day_off + monthly * tillagg)
  return round_ore_double((monthly * 12 * rate) / days_per_year)


def _fail(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"ok": False, "code": code, "details": details} if details is not None else {"ok": False, "code": code}


def _ok(data: Any) -> dict[str, Any]:
  return {"ok": True, "data": data}


def _or0(value: Any) -> float:
  """`Number(x) || 0`."""
  if value is None or isinstance(value, bool):
    return float(bool(value))
  f = js_to_number(value) if isinstance(value, str) else to_double(value)
  return 0.0 if math.isnan(f) else f


def _parse_int(value: str) -> float:
  """JS `parseInt(value)`: the leading integer after whitespace, NaN when there is none."""
  match = _LEADING_INT.match(value.lstrip())
  return float(int(match.group(0))) if match else math.nan


def _avgifter_rate_for(emp: dict[str, Any], settlement_year: int) -> float:
  """Age-tier avgifter rate for the semesterlöneskuld provision, evaluated against the settlement year (the NEXT
  vacation year, when the liability is paid out), as the per-run accruals credit 2940 (calculation-engine step 10).
  An absent or undecryptable personnummer falls back to the standard rate, mirroring the run engine."""
  if not emp.get("personnummer"):
    return STANDARD_AVGIFTER_RATE
  try:
    pnr = decrypt_personnummer(emp["personnummer"])
  except Exception:
    return STANDARD_AVGIFTER_RATE
  birth_year = _parse_int(pnr[0:4])
  if not math.isfinite(birth_year):
    return STANDARD_AVGIFTER_RATE
  if birth_year <= 1937:
    return 0
  if calculate_age_at_year_start(pnr, settlement_year) >= REDUCED_AVGIFT_AGE:
    return REDUCED_AVGIFTER_RATE
  return STANDARD_AVGIFTER_RATE


def _epoch_ms(date_iso: str) -> int:
  return (date.fromisoformat(date_iso) - date(1970, 1, 1)).days * 86_400_000


def _next_year_entitled(emp: dict[str, Any], new_year_start: str, new_year_end: str) -> float:
  """Prorated entitlement for the new year (Semesterlagen 3a §: round UP)."""
  employment_end = emp.get("employment_end")
  if employment_end and employment_end < new_year_start:
    return 0
  if emp["employment_start"] >= new_year_end:
    return 0
  year_start_ms = _epoch_ms(new_year_start)
  year_end_ms = _epoch_ms(new_year_end)
  from_ms = max(year_start_ms, _epoch_ms(emp["employment_start"]))
  to_ms = min(year_end_ms, _epoch_ms(employment_end) + 86_400_000) if employment_end else year_end_ms
  fraction = max(0, to_ms - from_ms) / (year_end_ms - year_start_ms)
  days_per_year = emp["vacation_days_per_year"]
  return min(days_per_year, math.ceil(fraction * to_double(days_per_year)))


async def _load_roster(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  found = await attempt(
    session,
    f"SELECT {_ROSTER_COLUMNS} FROM employees WHERE company_id = CAST(:c AS uuid) AND is_active = true "
    + "AND vacation_rule NOT IN ('none', 'semesterersattning')",
    {"c": str(company_id)},
  )
  if found.error is not None:
    return _fail("INTERNAL_ERROR", {"message": db_message(found.error)})
  return _ok(json_rows(found))


async def _covering_period(session: AsyncSession, company_id: Any, as_of_date: str, columns: str) -> tuple[dict[str, Any] | None, str | None]:
  """`fiscal_periods ... .lte('period_start', d).gte('period_end', d).maybeSingle()`: the row, or the error message."""
  found = await attempt(
    session,
    f"SELECT {columns} FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(CAST(:d AS text) AS date) "
    + "AND period_end >= CAST(CAST(:d AS text) AS date) LIMIT 2",
    {"c": str(company_id), "d": as_of_date},
  )
  if found.error is not None:
    return None, db_message(found.error)
  rows = json_rows(found)
  if len(rows) > 1:
    return None, SINGLE_ROW_MESSAGE
  return (rows[0] if rows else None), None


async def booked_vacation_balances(session: AsyncSession, company_id: Any, as_of_date: str) -> dict[str, Any]:
  """Booked 2920/2940 (credit-normal) as of a date, from the covering fiscal period."""
  period, error = await _covering_period(session, company_id, as_of_date, "id, period_start, period_end")
  if error is not None:
    return _fail("INTERNAL_ERROR", {"message": error})
  if period is None:
    return _fail("VALIDATION_ERROR", {"message": f"Ingen räkenskapsperiod täcker {as_of_date}."})

  # Reads 29xx semesterlöneskuld accounts (class 2).
  tb = await reports.generate_trial_balance(session, company_id, period["id"], closing_entry="include", to_date=as_of_date)

  def balance_of(account: str) -> float:
    row = next((r for r in tb["rows"] if r["account_number"] == account), None)
    if row is None:
      return 0
    # 2920/2940 are credit-normal liabilities.
    return round_ore_double(to_double(row["closing_credit"]) - to_double(row["closing_debit"]))

  return _ok({"booked2920": balance_of("2920"), "booked2940": balance_of("2940")})


def _ledger_value(ledger: dict[str, Any] | None, key: str, fallback: Any) -> Any:
  """`ledger?.<key> ?? fallback`."""
  value = ledger.get(key) if ledger is not None else None
  return fallback if value is None else value


async def preview_vacation_year_close(session: AsyncSession, company_id: Any, closing_year_start: str) -> dict[str, Any]:
  basis = await get_vacation_year_basis(session, company_id)
  bounds = get_vacation_year_bounds(closing_year_start)
  year_end = day_before(bounds["end"])
  new_year_start = bounds["end"]
  new_year_bounds = get_vacation_year_bounds(new_year_start)

  # A year can only be closed once it has ended.
  today = datetime.now(UTC).date().isoformat()
  if today < bounds["end"]:
    return _fail("VACATION_YEAR_NOT_ENDED", {"vacation_year_start": closing_year_start, "vacation_year_end": year_end})

  # Replay guard for previews too: a closed year has a frozen report already.
  existing = await attempt(
    session,
    "SELECT id FROM vacation_year_closures WHERE company_id = CAST(:c AS uuid) AND vacation_year_start::text = :y",
    {"c": str(company_id), "y": closing_year_start},
  )
  if len(existing.rows) == 1:
    return _fail("VACATION_YEAR_ALREADY_CLOSED", {"vacation_year_start": closing_year_start})

  roster = await _load_roster(session, company_id)
  if not roster["ok"]:
    return roster
  employees: list[dict[str, Any]] = roster["data"]

  # Make sure the closing year's ledger rows exist and are recomputed as of the year end (seeds from cutover/legacy
  # data on first touch).
  sync = await sync_vacation_ledger_for_employees(session, company_id, [e["id"] for e in employees], year_end)
  if not sync["ok"]:
    return _fail("INTERNAL_ERROR", {"message": sync.get("message")})

  ledger_found = await attempt(
    session,
    f"SELECT {_LEDGER_COLUMNS} FROM employee_vacation_balances WHERE company_id = CAST(:c AS uuid) AND vacation_year_start::text = :y",
    {"c": str(company_id), "y": closing_year_start},
  )
  if ledger_found.error is not None:
    return _fail("INTERNAL_ERROR", {"message": db_message(ledger_found.error)})
  ledger_by_employee = {r["employee_id"]: r for r in json_rows(ledger_found)}

  # Cutover pools: förskott days taken during the closing year are the imported pool minus what the ledger still
  # holds, and only the year that contains cutover_date ever seeded that pool.
  opening_found = await attempt(
    session,
    "SELECT employee_id, cutover_date, vacation_advance_days_remaining FROM employee_opening_balances WHERE company_id = CAST(:c AS uuid)",
    {"c": str(company_id)},
  )
  if opening_found.error is not None:
    return _fail("INTERNAL_ERROR", {"message": db_message(opening_found.error)})
  opening_by_employee = {o["employee_id"]: o for o in json_rows(opening_found)}

  closing_year = int(closing_year_start[0:4])
  # The rolled liability is paid out during the new vacation year: the avgifter age tier is evaluated against it.
  settlement_year = int(new_year_start[0:4])
  rows: list[dict[str, Any]] = []

  for emp in employees:
    ledger = ledger_by_employee.get(emp["id"])
    entitled = _ledger_value(ledger, "entitled_days", emp["vacation_days_per_year"])
    taken = _ledger_value(ledger, "taken_days", 0)
    # Sparade dagar still held: the seeded years minus what 'saved' vacation lines consumed during the year.
    saved_before = remaining_saved_days(_ledger_value(ledger, "saved_days", {}), _ledger_value(ledger, "saved_days_taken", {}))
    remaining = max(0, round_ore_double(entitled - taken))

    opening = opening_by_employee.get(emp["id"])
    cutover_in_closing_year = opening is not None and closing_year_start <= opening["cutover_date"] < bounds["end"]
    advance_seed = (opening["vacation_advance_days_remaining"] or 0) if opening is not None and cutover_in_closing_year else 0
    advance_taken = max(0, round_ore_double(advance_seed - _ledger_value(ledger, "advance_days", advance_seed))) if ledger is not None else 0
    unpaid_lapsed = _ledger_value(ledger, "unpaid_days", 0)

    # Semesterlagen 18 §: only days exceeding the 20-day floor are saveable.
    saveable = max(0, min(remaining, entitled - 20))
    untaken_below_floor = round_ore_double(remaining - saveable)

    # 5-year expiry: a day saved in origin year X is takeable through X + 5. Rolling into the new year, origins
    # <= closingYear - 5 fall out.
    expiring: float = 0
    saved_after: dict[str, float] = {}
    for origin_year in js_key_order(saved_before):
      num_days = _or0(saved_before[origin_year])
      if num_days <= 0:
        continue
      if js_to_number(origin_year) <= closing_year - 5:
        expiring = round_ore_double(expiring + num_days)
      else:
        saved_after[origin_year] = num_days
    if saveable > 0:
      saved_after[str(closing_year)] = round_ore_double(saved_after.get(str(closing_year), 0) + saveable)

    day_value = day_value_sek(emp)
    # The liability covers everything still owed: this year's untaken days (incl. the below-floor flag) + all saved
    # days + expiring days awaiting payout.
    saved_total: float = 0
    for origin_year in js_key_order(saved_before):
      saved_total += _or0(saved_before[origin_year])
    liability_days = round_ore_double(remaining + saved_total)
    liability = round_ore_double(liability_days * day_value)

    rows.append(
      {
        "employee_id": emp["id"],
        "employee_name": f"{emp['first_name']} {emp['last_name']}",
        "vacation_rule": emp["vacation_rule"],
        "entitled_days": entitled,
        "taken_days": taken,
        "remaining_days": remaining,
        "saveable_days": saveable,
        "untaken_below_floor_days": untaken_below_floor,
        "expiring_days": expiring,
        "unpaid_days_lapsed": unpaid_lapsed,
        "advance_days_taken": advance_taken,
        "saved_days_before": saved_before,
        "saved_days_after": saved_after,
        # Förskott days taken this year were paid before they were earned: they come off the new year's entitlement.
        "next_year_entitled": max(0, round_ore_double(_next_year_entitled(emp, new_year_start, new_year_bounds["end"]) - advance_taken)),
        "day_value_sek": day_value,
        "computed_liability_sek": liability,
        "avgifter_rate": _avgifter_rate_for(emp, settlement_year),
      }
    )

  computed_liability = to_double(sum_ore(r["computed_liability_sek"] for r in rows))
  computed_avgifter = to_double(sum_ore(round_ore_double(r["computed_liability_sek"] * r["avgifter_rate"]) for r in rows))

  booked = await booked_vacation_balances(session, company_id, year_end)
  if not booked["ok"]:
    return booked

  drift2920 = round_ore_double(computed_liability - booked["data"]["booked2920"])
  drift2940 = round_ore_double(computed_avgifter - booked["data"]["booked2940"])

  return _ok(
    {
      "vacation_year_start": closing_year_start,
      "vacation_year_end": year_end,
      "next_year_start": new_year_start,
      "basis": basis,
      "rows": rows,
      "sek": {
        "computed_liability": computed_liability,
        "computed_avgifter": computed_avgifter,
        "booked_2920": booked["data"]["booked2920"],
        "booked_2940": booked["data"]["booked2940"],
        "drift_2920": drift2920,
        "drift_2940": drift2940,
        "adjustment_needed": abs(drift2920) > DRIFT_TOLERANCE_SEK or abs(drift2940) > DRIFT_TOLERANCE_SEK,
      },
      "adjustment_date": year_end,
    }
  )


def _adjustment_lines(cost_account: str, liability_account: str, drift: float, description: str) -> list[dict[str, Any]]:
  amount = from_double(abs(drift))
  if drift > 0:
    return [
      {"account_number": cost_account, "debit_amount": amount, "credit_amount": 0, "line_description": description},
      {"account_number": liability_account, "debit_amount": 0, "credit_amount": amount, "line_description": description},
    ]
  return [
    {"account_number": liability_account, "debit_amount": amount, "credit_amount": 0, "line_description": description},
    {"account_number": cost_account, "debit_amount": 0, "credit_amount": amount, "line_description": description},
  ]


async def commit_vacation_year_close(session: AsyncSession, company_id: Any, user_id: Any, closing_year_start: str, *, book_adjustment: bool) -> dict[str, Any]:
  preview = await preview_vacation_year_close(session, company_id, closing_year_start)
  if not preview["ok"]:
    return preview
  report = preview["data"]

  # Period-lock pre-check BEFORE any writes so a locked bokslut period fails the whole close cleanly (the DB trigger
  # is the backstop).
  if book_adjustment and report["sek"]["adjustment_needed"]:
    verdict = await public_v1.check_period_lock(session, company_id, report["adjustment_date"])
    if verdict.get("locked"):
      details = {k: verdict[k] for k in ("reason", "fiscal_period_id") if verdict.get(k) is not None}
      return _fail("PERIOD_LOCKED", {**details, "adjustment_date": report["adjustment_date"]})

  # 1. Closure row: the UNIQUE constraint is the replay anchor.
  closure = await insert_returning(
    session,
    "vacation_year_closures",
    {"company_id": str(company_id), "vacation_year_start": closing_year_start, "closed_by": str(user_id), "report": report},
    returning="id",
  )
  if closure.error is not None:
    if sqlstate(closure.error) == "23505":
      return _fail("VACATION_YEAR_ALREADY_CLOSED", {"vacation_year_start": closing_year_start})
    return _fail("INTERNAL_ERROR", {"message": db_message(closure.error)})
  closure_id = str(closure.rows[0]["id"])

  # 2. Close the year's ledger rows.
  closed = await update_returning(
    session, "employee_vacation_balances", {"status": "closed"}, {"company_id": company_id, "vacation_year_start": closing_year_start}, returning="id"
  )
  if closed.error is not None:
    return _fail("INTERNAL_ERROR", {"message": db_message(closed.error)})

  # 3. Next-year rows: entitlement + rolled saved days + forced payouts. The upsert MERGES over any lazy-seeded row;
  #    taken_days is recomputed by the sync below, so seeding it 0 here is safe.
  next_rows = [
    {
      "company_id": str(company_id),
      "employee_id": row["employee_id"],
      "vacation_year_start": report["next_year_start"],
      "entitled_days": row["next_year_entitled"],
      "accrued_days": 0,
      "taken_days": 0,
      "saved_days": row["saved_days_after"],
      "forced_payout_days": row["expiring_days"],
      "status": "open",
      # Unpaid days lapse, förskott was a cutover-only grant, and the new year's saved seed starts unconsumed.
      "unpaid_days": 0,
      "advance_days": 0,
      "saved_days_taken": {},
    }
    for row in report["rows"]
  ]
  if next_rows:
    upserted = await upsert_many_returning(
      session, "employee_vacation_balances", next_rows, on_conflict="company_id, employee_id, vacation_year_start", returning="id"
    )
    if upserted.error is not None:
      return _fail("INTERNAL_ERROR", {"message": db_message(upserted.error)})

  # Recompute taken_days on the fresh rows from any already-booked runs in the new year (non-fatal, same contract as
  # the booking hook).
  await sync_vacation_ledger_for_employees(session, company_id, [r["employee_id"] for r in report["rows"]])

  # 4. Drift adjustment verifikation (7290/2920 + 7519/2940).
  adjustment_entry_id: str | None = None
  if book_adjustment and report["sek"]["adjustment_needed"]:
    period, _ = await _covering_period(session, company_id, report["adjustment_date"], "id")
    if period is None:
      return _fail("VALIDATION_ERROR", {"message": f"Ingen räkenskapsperiod täcker {report['adjustment_date']}."})

    lines: list[dict[str, Any]] = []
    d2920 = report["sek"]["drift_2920"]
    if abs(d2920) > DRIFT_TOLERANCE_SEK:
      lines += _adjustment_lines("7290", "2920", d2920, "Justering semesterlöneskuld")
    d2940 = report["sek"]["drift_2940"]
    if abs(d2940) > DRIFT_TOLERANCE_SEK:
      lines += _adjustment_lines("7519", "2940", d2940, "Justering upplupna avgifter semester")

    if lines:
      try:
        # The savepoint keeps the closure and the day roll when the posting fails, as the TS's separate statements did.
        async with session.begin_nested():
          entry = await engine.create_journal_entry(
            session,
            company_id,
            user_id,
            {
              "fiscal_period_id": period["id"],
              "entry_date": report["adjustment_date"],
              "description": f"Semesterårsavslut {closing_year_start[0:4]}: justering semesterlöneskuld",
              "source_type": "salary_payment",
              "source_id": closure_id,
              "lines": lines,
            },
          )
      except Exception as err:
        # The days roll committed; the adjustment did not. The closure row (sans adjustment_entry_id) shows exactly
        # what is missing, and the entry can be posted manually from the report.
        return _fail("VACATION_CLOSE_ADJUSTMENT_FAILED", {"closure_id": closure_id, "message": str(err) or "unknown"})
      adjustment_entry_id = str(entry["id"])
      linked = await update_returning(session, "vacation_year_closures", {"adjustment_entry_id": adjustment_entry_id}, {"id": closure_id}, returning="id")
      if linked.error is not None:
        # The verifikat IS posted; only the closure link failed. Surface it with the entry id so nobody re-posts the
        # adjustment manually.
        return _fail(
          "VACATION_CLOSE_ADJUSTMENT_FAILED",
          {
            "closure_id": closure_id,
            "adjustment_entry_id": adjustment_entry_id,
            "message": f"Justeringsverifikatet är bokfört men kunde inte länkas till semesterårsavslutet: {db_message(linked.error)}",
          },
        )

  return _ok({"closure_id": closure_id, "adjustment_entry_id": adjustment_entry_id, "report": report})
