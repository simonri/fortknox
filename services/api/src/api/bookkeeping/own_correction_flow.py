"""A verifikat a register names, and when its rättelse goes through that register's own flow instead of the generic one
(port of src/lib/core/bookkeeping/own-correction-flow.ts, bookkeeping.api.17; ported early by bookkeeping.delta.26,
whose rättelse preview asks it).

Three registers name a verifikat by a pointer the database never moves: the year's opening balance
(fiscal_periods.opening_balance_entry_id), a booked salary run (salary_runs.*_entry_id; the verifikat's source_id names
the run) and a planenlig avskrivning in the asset register (depreciation_schedules.journal_entry_id, the sidoordnad
register of BFL 5 kap 4 §). A generic rättelse reverses the verifikat and books a correction the register does not
name, so it is refused, but only while the register's own flow can make the correction:

- Korrigera ingående balanser: not in a closed or locked year, not when the year's first day is on or before the
  company lock date, and not once a bokslut is posted in the year;
- Korrigera lönekörning: reverses every verifikat of the run on its own date, so not while one is behind a lock;
- the asset register: the reversal of an avskrivning releases its row and the year is booked again, in the open year.

Where the flow cannot act the generic rättelse stays the way, above all for a correction moved out of a locked year.
Reads only for those three source types. The registers are read by table, so the ledger imports no block.
"""

from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_status import resolve_period_locks_for_dates, resolve_period_status_for_date
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.service import (
  BookkeepingDatabaseError,
  DepreciationCorrectionOwnFlowError,
  OpeningBalanceCorrectionOwnFlowError,
  SalaryRunCorrectionOwnFlowError,
)

# Every read here fails as one operation: the register could not be read.
_LOAD = "load_correction_register"

SALARY_RUN_OWN_FLOW_HINT = "salary_run_correction_own_flow"
"""The HINT correct_entry_lines_inline and correct_entry_metadata raise with when they refuse a booked salary run's
verifikat by the rule _refuse_salary_run reads; the DETAIL is the run's id."""


class CorrectionTarget(Protocol):
  """Where the storno lands (storno_target.assert_storno_target)."""

  @property
  def moved(self) -> bool: ...


async def assert_no_own_correction_flow(session: AsyncSession, company_id: UUID | str, original: Mapping[str, Any], target: CorrectionTarget) -> None:
  """Raises the register's refusal when the verifikat is one a register names and that register's own flow can correct
  it now. Moved, no register's flow can act. A failed read raises BookkeepingDatabaseError: unknown is never let
  through."""
  if target.moved:
    return
  match original.get("source_type"):
    case "opening_balance":
      await _refuse_opening_balance(session, company_id, original)
    case "salary_payment":
      await _refuse_salary_run(session, company_id, original)
    case "year_end":
      await _refuse_depreciation(session, company_id, original)
    case _:
      return


async def _read(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError as e:
    raise BookkeepingDatabaseError(_LOAD, pg_error_message(e), pg_error_code(e)) from e
  return [pg_row(row) for row in rows]


async def _refuse_opening_balance(session: AsyncSession, company_id: UUID | str, original: Mapping[str, Any]) -> None:
  """The verifikat the year names as its opening balance, while Korrigera ingående balanser can correct it."""
  years = await _read(
    session,
    "SELECT id, period_start, opening_balances_set FROM fiscal_periods"
    + " WHERE company_id = :c AND opening_balance_entry_id = CAST(CAST(:e AS text) AS uuid) LIMIT 1",
    {"c": str(company_id), "e": str(original["id"])},
  )
  # No year names it (an IB booked without the pointer, or one replaced): Korrigera ingående balanser corrects the IB
  # the year names, not this one.
  if not years or not years[0]["opening_balances_set"]:
    return
  year = years[0]
  closing = await _read(
    session,
    "SELECT id FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid)"
    + " AND source_type = 'year_end' AND status = 'posted' LIMIT 1",
    {"c": str(company_id), "p": year["id"]},
  )
  # A bokslut posted in the year: Korrigera ingående balanser refuses until it is reversed.
  if closing:
    return
  # The flow books on the year's first day; the verifikat's own date is open (not moved).
  if year["period_start"] != original["entry_date"]:
    first_day = await resolve_period_status_for_date(session, company_id, year["period_start"])
    if first_day.lookup_failed:
      raise BookkeepingDatabaseError(_LOAD, "the lock of the year could not be read")
    if first_day.status != "open":
      return
  raise OpeningBalanceCorrectionOwnFlowError(year["id"])


async def _refuse_salary_run(session: AsyncSession, company_id: UUID | str, original: Mapping[str, Any]) -> None:
  """A verifikat of a booked salary run, while Korrigera lönekörning can reverse the run: the run source_id names, only
  when it is booked and one of its pointers names the verifikat."""
  if not original.get("source_id"):
    return
  runs = await _read(
    session,
    "SELECT id, status, salary_entry_id, avgifter_entry_id, vacation_entry_id, pension_entry_id FROM salary_runs"
    + " WHERE company_id = :c AND id = CAST(CAST(:r AS text) AS uuid)",
    {"c": str(company_id), "r": str(original["source_id"])},
  )
  if not runs or runs[0]["status"] != "booked":
    return
  run = runs[0]
  run_entry_ids = [run[key] for key in ("salary_entry_id", "avgifter_entry_id", "vacation_entry_id", "pension_entry_id") if run[key]]
  if str(original["id"]) not in run_entry_ids:
    return

  # Korrigera lönekörning reverses each posted verifikat of the run on its own date: one behind a lock stops it. The
  # run books them all on its payment date, so normally there is no other date to ask.
  entries = await _read(
    session,
    "SELECT id, entry_date, status FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))",
    {"c": str(company_id), "ids": run_entry_ids},
  )
  other_dates = [e["entry_date"] for e in entries if e["status"] == "posted" and e["entry_date"] != original["entry_date"]]
  if other_dates:
    for verdict in (await resolve_period_locks_for_dates(session, company_id, other_dates)).values():
      if verdict.status.lookup_failed:
        raise BookkeepingDatabaseError(_LOAD, "the lock of a run verifikat could not be read")
      if verdict.status.status != "open":
        return
  raise SalaryRunCorrectionOwnFlowError(run["id"])


def salary_run_own_flow_refusal(hint: str | None, details: str | None) -> SalaryRunCorrectionOwnFlowError | None:
  """The database's refusal of a booked salary run's verifikat as the error correct_entry raises for it, so the inline
  rättelse answers SALARY_RUN_CORRECTION_OWN_FLOW with details.salaryRunId on every door; None for any other error."""
  if hint != SALARY_RUN_OWN_FLOW_HINT or not details:
    return None
  return SalaryRunCorrectionOwnFlowError(details)


async def _refuse_depreciation(session: AsyncSession, company_id: UUID | str, original: Mapping[str, Any]) -> None:
  """A planenlig avskrivning the asset register names: its year is open here, so Återför and a new booking from the
  register can act."""
  rows = await _read(
    session,
    "SELECT asset_id FROM depreciation_schedules WHERE company_id = :c AND journal_entry_id = CAST(CAST(:e AS text) AS uuid) LIMIT 1",
    {"c": str(company_id), "e": str(original["id"])},
  )
  if rows:
    raise DepreciationCorrectionOwnFlowError(rows[0]["asset_id"])
