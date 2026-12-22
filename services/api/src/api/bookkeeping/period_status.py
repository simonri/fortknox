"""The period verdict for one date, "can a verifikation with this entry_date be posted right now?", read the way the DB
triggers enforce it (port of src/lib/core/bookkeeping/period-status.ts, bookkeeping.api.17; ported early by
bookkeeping.delta.26, whose own-correction-flow asks it for several dates).

Its own module, apart from period_service, which re-exports resolve_period_status_for_date.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import SINGLE_ROW_MESSAGE, pg_error_message, pg_row, pg_value
from api.common.dates import add_days_iso

log = structlog.get_logger("period-service")

type PeriodStatusValue = Literal["open", "locked", "closed"]
type PeriodLockLayer = Literal["company_lock_date", "fiscal_period"]


@dataclass(frozen=True, slots=True)
class PeriodStatusForDate:
  period_id: str | None
  status: PeriodStatusValue
  # For `locked`: the period's locked_at or the company-wide bookkeeping_locked_through; None otherwise.
  lock_date: str | None
  # True when the lock lookup itself failed; `status` is then `locked` (fail closed).
  lookup_failed: bool | None = None


class PeriodLockFacts(TypedDict):
  """What the verdict reads of a fiscal period (the period covering a date)."""

  id: str
  is_closed: NotRequired[bool | None]
  locked_at: NotRequired[str | None]


@dataclass(frozen=True, slots=True)
class PeriodLockForDate:
  """The verdict of resolvePeriodStatusForDate with the layer that decided it (None when open or the lookup failed)."""

  status: PeriodStatusForDate
  layer: PeriodLockLayer | None


def _period_lookup_failed(company_id: UUID | str, date: str, stage: str, reason: str) -> PeriodLockForDate:
  log.error("period status lookup failed, failing closed", companyId=str(company_id), date=date, stage=stage, reason=reason)
  return PeriodLockForDate(PeriodStatusForDate(period_id=None, status="locked", lock_date=None, lookup_failed=True), None)


async def resolve_period_status_for_date(session: AsyncSession, company_id: UUID | str, date: str) -> PeriodStatusForDate:
  """The company-wide bookkeeping_locked_through, then the fiscal period covering the date. Fails CLOSED: a failed
  lookup reports `locked` with lookup_failed."""
  return (await resolve_period_lock_for_date(session, company_id, date)).status


def period_lock_verdict(date: str, lock_through: str | None, period: PeriodLockFacts | None) -> PeriodLockForDate:
  """The verdict for one date from the two facts the DB triggers read: the company lock date and the fiscal period
  covering the date (None when none does). The one definition; every other reader answers through it."""
  if lock_through and date <= lock_through:
    return PeriodLockForDate(PeriodStatusForDate(period_id=period["id"] if period else None, status="locked", lock_date=lock_through), "company_lock_date")
  if not period:
    # No covering period: open at this layer; the engine's ensure-period helper creates one on write.
    return PeriodLockForDate(PeriodStatusForDate(period_id=None, status="open", lock_date=None), None)
  if period.get("is_closed"):
    return PeriodLockForDate(PeriodStatusForDate(period_id=period["id"], status="closed", lock_date=None), "fiscal_period")
  locked_at = period.get("locked_at")
  if locked_at:
    return PeriodLockForDate(PeriodStatusForDate(period_id=period["id"], status="locked", lock_date=locked_at), "fiscal_period")
  return PeriodLockForDate(PeriodStatusForDate(period_id=period["id"], status="open", lock_date=None), None)


class BookableFiscalPeriod(TypedDict):
  period_start: str
  period_end: str
  is_closed: bool | None
  locked_at: str | None


@dataclass(frozen=True, slots=True)
class BookableDate:
  date: str
  reason: Literal["company_lock_date", "period_closed", "period_locked"] | None


def first_bookable_date(date: str, locked_through: str | None, fiscal_periods: list[BookableFiscalPeriod]) -> BookableDate:
  """firstBookableDate: the first date on or after `date`
  that neither the company lock date nor a closed or locked period covers, and why it moved."""
  first = date
  reason: Literal["company_lock_date", "period_closed", "period_locked"] | None = None
  if locked_through and first <= locked_through:
    first = add_days_iso(locked_through, 1)
    reason = "company_lock_date"
  for fp in sorted(fiscal_periods, key=lambda p: p["period_start"]):
    if fp["period_start"] > first or fp["period_end"] < first:
      continue
    if not fp["is_closed"] and not fp["locked_at"]:
      break
    reason = reason or ("period_closed" if fp["is_closed"] else "period_locked")
    first = add_days_iso(fp["period_end"], 1)
  return BookableDate(first, reason)


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
  """The rows of a read, or why it failed; its own savepoint, so a refused read leaves the transaction usable."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError as e:
    return [], pg_error_message(e)
  except Exception as e:
    return [], str(e)
  return [pg_row(row) for row in rows], None


async def _read_lock_date(session: AsyncSession, company_id: UUID | str) -> tuple[str | None, str | None]:
  """The company-wide lock date, or why it could not be read."""
  rows, failed = await _rows(session, "SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c", {"c": company_id})
  if failed is None and len(rows) > 1:
    failed = SINGLE_ROW_MESSAGE
  return (pg_value(rows[0]["bookkeeping_locked_through"]) if rows and failed is None else None), failed


_COVERS = " WHERE company_id = :c AND period_start <= CAST(CAST(:last AS text) AS date) AND period_end >= CAST(CAST(:first AS text) AS date)"


async def resolve_period_lock_for_date(session: AsyncSession, company_id: UUID | str, date: str) -> PeriodLockForDate:
  """resolve_period_status_for_date's verdict plus the layer that locked it, for a caller that reports the reason."""
  lock_through, failed = await _read_lock_date(session, company_id)
  if failed is not None:
    # Unknown company lock date: the date could be behind it. Fail closed.
    return _period_lookup_failed(company_id, date, "company_settings", failed)
  params = {"c": company_id, "last": date, "first": date}
  if lock_through and date <= lock_through:
    # The covering period, for widget greying; a failure here only costs the period_id.
    covering, _ = await _rows(session, "SELECT id FROM fiscal_periods" + _COVERS, params)
    return period_lock_verdict(date, lock_through, {"id": covering[0]["id"]} if len(covering) == 1 else None)

  rows, failed = await _rows(session, "SELECT id, is_closed, locked_at FROM fiscal_periods" + _COVERS, params)
  if failed is None and len(rows) > 1:
    failed = SINGLE_ROW_MESSAGE
  if failed is not None:
    return _period_lookup_failed(company_id, date, "fiscal_periods", failed)
  return period_lock_verdict(date, lock_through, _facts(rows[0]) if rows else None)


def _facts(row: dict[str, Any]) -> PeriodLockFacts:
  return {"id": row["id"], "is_closed": row["is_closed"], "locked_at": row["locked_at"]}


async def resolve_period_locks_for_dates(session: AsyncSession, company_id: UUID | str, dates: Sequence[str]) -> dict[str, PeriodLockForDate]:
  """resolve_period_lock_for_date for several dates in two reads: the company lock date once, and every fiscal period
  that can cover one of the dates. Fails closed exactly like the single read: a failed settings read answers every
  date lookup_failed; a failed period read, or two periods covering one date, answers that date lookup_failed unless
  the company lock date already locks it."""
  verdicts: dict[str, PeriodLockForDate] = {}
  wanted = sorted(set(dates))
  if not wanted:
    return verdicts
  lock_through, failed = await _read_lock_date(session, company_id)
  if failed is not None:
    return {date: _period_lookup_failed(company_id, date, "company_settings", failed) for date in wanted}

  rows, failed = await _rows(
    session,
    "SELECT id, period_start, period_end, is_closed, locked_at FROM fiscal_periods" + _COVERS,
    {"c": company_id, "last": wanted[-1], "first": wanted[0]},
  )
  for date in wanted:
    covering = [row for row in rows if row["period_start"] <= date <= row["period_end"]]
    unreadable = failed if failed is not None else ("more than one fiscal period covers the date" if len(covering) > 1 else None)
    if unreadable is not None and not (lock_through and date <= lock_through):
      verdicts[date] = _period_lookup_failed(company_id, date, "fiscal_periods", unreadable)
      continue
    verdicts[date] = period_lock_verdict(date, lock_through, _facts(covering[0]) if covering and unreadable is None else None)
  return verdicts
