"""Where a storno may be dated (port of src/lib/core/bookkeeping/storno-target.ts, bookkeeping.api.17; ported early
by bookkeeping.delta.20, whose reverse_entry checks its target through it before any voucher number is drawn).

A storno is refused while the original already has one standing, outside the original's fiscal year, and in a
closed or locked period; a caller that asks for it is moved to the first open period instead (the date stays fixed
for opening balances, year-end and VAT settlements).
"""

from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import resolve_period_status_for_date
from api.bookkeeping.period_status import BookableFiscalPeriod, first_bookable_date
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_value
from api.bookkeeping.service import (
  BookkeepingDatabaseError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  NoOpenPeriodForDateError,
  TargetPeriodClosedError,
  TargetPeriodLockedError,
)
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.zod import js_trim

# date-fixed-source-types.ts (bookkeeping.api.16): verifikat whose date the law or the flow fixes.
DATE_FIXED_SOURCE_TYPES: tuple[str, ...] = ("opening_balance", "year_end", "vat_settlement")


@dataclass(frozen=True, slots=True)
class StornoTarget:
  date: str
  fiscal_period_id: str
  moved: bool


async def assert_storno_target(
  session: AsyncSession, company_id: Any, original: dict[str, Any], date: str | None = None, *, in_first_open_period_when_locked: bool = False
) -> StornoTarget:
  """The date and period the storno of `original` posts on: `date` (the original's date by default) inside the
  original's fiscal year and in an open period, or, when asked and the date was not chosen, the first open period."""
  await _assert_no_standing_storno(session, company_id, original["id"])
  target = date if date is not None else original["entry_date"]
  try:
    async with session.begin_nested():
      period = (
        (
          await session.execute(
            text(
              "SELECT name, to_char(period_start, 'YYYY-MM-DD') AS period_start, to_char(period_end, 'YYYY-MM-DD') AS period_end"
              + " FROM fiscal_periods WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
            ),
            {"id": str(original["fiscal_period_id"]), "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    period = None
  if period is None:
    raise FiscalPeriodNotFoundError()
  if target < period["period_start"] or target > period["period_end"]:
    raise EntryDateOutsideFiscalPeriodError(target, period["name"], period["period_start"], period["period_end"])

  status = await resolve_period_status_for_date(session, str(company_id), target)
  if status.status == "open":
    return StornoTarget(target, str(original["fiscal_period_id"]), moved=False)
  movable = (
    in_first_open_period_when_locked and date is None and not status.lookup_failed and (original.get("source_type") or "") not in DATE_FIXED_SOURCE_TYPES
  )
  if movable:
    moved = await _first_open_period_target(session, company_id, original["entry_date"])
    return StornoTarget(moved[0], moved[1], moved=True)
  if status.status == "closed":
    raise TargetPeriodClosedError(target)
  raise TargetPeriodLockedError(target, status.lock_date)


def correction_date_in_first_open_period(
  original_date: str, today: str, locked_through: str | None, fiscal_periods: list[dict[str, Any]]
) -> tuple[str, str | None]:
  """The first bookable date on or after the original's, clamped into its period by today: (date, fiscal_period_id),
  the period None when no period covers it."""
  bookable = [cast(BookableFiscalPeriod, fp) for fp in fiscal_periods]
  first = first_bookable_date(original_date, locked_through, bookable).date
  period = next((fp for fp in fiscal_periods if fp["period_start"] <= first and fp["period_end"] >= first), None)
  if period is None:
    return first, None
  return sorted([first, today, period["period_end"]])[1], period["id"]


async def _first_open_period_target(session: AsyncSession, company_id: Any, original_date: str) -> tuple[str, str]:
  try:
    async with session.begin_nested():
      locked_through = (
        await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": str(company_id)})
      ).scalar_one_or_none()
  except DBAPIError as e:
    raise BookkeepingDatabaseError("load_open_periods", pg_error_message(e), pg_error_code(e)) from None
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(
              "SELECT id::text AS id, to_char(period_start, 'YYYY-MM-DD') AS period_start, to_char(period_end, 'YYYY-MM-DD') AS period_end, is_closed,"
              + " locked_at FROM fiscal_periods WHERE company_id = :c AND period_end >= CAST(:d AS text)::date ORDER BY period_start"
            ),
            {"c": str(company_id), "d": original_date},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise BookkeepingDatabaseError("load_open_periods", pg_error_message(e), pg_error_code(e)) from None
  periods = [{**r, "locked_at": pg_value(r["locked_at"])} for r in rows]
  date, fiscal_period_id = correction_date_in_first_open_period(
    original_date, today_iso_stockholm(), pg_value(locked_through) if locked_through else None, periods
  )
  if not fiscal_period_id:
    raise NoOpenPeriodForDateError(date)
  return date, fiscal_period_id


async def standing_storno_of(session: AsyncSession, company_id: Any, original_id: str) -> dict[str, str] | None:
  """The posted storno that reverses `original_id`, if one stands."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT id::text FROM journal_entries WHERE company_id = :c AND reverses_id = CAST(:o AS uuid) AND status = 'posted' LIMIT 1"),
          {"c": str(company_id), "o": original_id},
        )
      ).scalar_one_or_none()
  except DBAPIError as e:
    raise BookkeepingDatabaseError("load_stornos_of_original", pg_error_message(e), pg_error_code(e)) from None
  return {"id": row} if row is not None else None


async def _assert_no_standing_storno(session: AsyncSession, company_id: Any, original_id: str) -> None:
  if await standing_storno_of(session, company_id, original_id):
    raise EntryAlreadyReversedError()


async def is_standing_storno(session: AsyncSession, company_id: Any, original_id: str, storno_id: str) -> bool:
  """Whether `storno_id` is the first posted storno of the original (by voucher number, then id)."""
  try:
    async with session.begin_nested():
      first = (
        await session.execute(
          text(
            "SELECT id::text FROM journal_entries WHERE company_id = :c AND reverses_id = CAST(:o AS uuid) AND status = 'posted'"
            + " ORDER BY voucher_number, id LIMIT 1"
          ),
          {"c": str(company_id), "o": original_id},
        )
      ).scalar_one_or_none()
  except DBAPIError as e:
    raise BookkeepingDatabaseError("load_stornos_of_original", pg_error_message(e), pg_error_code(e)) from None
  return first == storno_id


def original_voucher_reference(original: dict[str, Any]) -> str:
  return f"{format_voucher(original)} ({original['entry_date']})"


def moved_storno_description(original: dict[str, Any]) -> str:
  return f"Storno av verifikat {original_voucher_reference(original)}: {original['description']}"


def moved_correction_description(original: dict[str, Any], own_text: str | None = None) -> str:
  reference = original_voucher_reference(original)
  text_ = js_trim(own_text) if own_text else ""
  return f"{text_} (rättelse av verifikat {reference})" if text_ else f"Rättelse av verifikat {reference}: {original['description']}"
