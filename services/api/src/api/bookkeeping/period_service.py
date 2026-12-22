"""Fiscal period transitions: lock, unlock, close, klarmarkera and its undo, the next-period lookup and the period
status for a date, and the next period's creation (port of lib/core/bookkeeping/period-service.ts, whole; ported early
by bookkeeping.api.01, createNextPeriod with the year-end service).

The functions raise a plain error with the TS's message on a refusal. At the f55bc8614 pin the refusals of lock_period
(brought there early by bookkeeping.delta.03 for the lock route) and of unlock, klarmarkera and its undo
(bookkeeping.delta.26, whose fiscal-year service reads them) carry their codes, as codedRefusal/userFacing did. So are,
brought by bookkeeping.delta.24 with their tests: the SIE import hold in close_period and klarmarkera, the audit row's
error-level report, create_next_period's Swedish name and chain healing, and the previous-year lookup.
close_period's and create_next_period's codes and hasEnded wait for bookkeeping.delta.28.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import SINGLE_ROW_MESSAGE, pg_error_message, pg_row, pg_value
from api.bookkeeping.sie_import_hold import assert_no_unfinished_sie_import, sie_hold_refusal
from api.bookkeeping.suggest_fiscal_period import fiscal_year_name, next_fiscal_year_range
from api.bookkeeping.validate_period_duration import validate_period_duration
from api.common.dates import add_days_iso, today_iso_utc
from api.common.js_error import database_error_fields
from api.common.logger import create_logger
from api.common.user_facing import user_facing
from api.events.bus import event_bus
from api.events.types import PeriodLocked, PeriodUnlocked, event
from api.transactions import service as banking

log = structlog.get_logger("period-service")
# The period decisions' audit row: its failure has to reach the observability sink.
_audit_log = create_logger("period-service")

type PeriodRow = dict[str, Any]
"""A fiscal_periods row as PostgREST's JSON carried it (uuid and date columns as text)."""


class PeriodServiceError(Exception):
  """A period transition refused (the TS's `throw new Error(message)`)."""


def _coded(code: str, message_en: str) -> PeriodServiceError:
  """codedRefusal(code, message_en), keeping the PeriodServiceError type the callers catch."""
  err = PeriodServiceError(message_en)
  err.code = code  # type: ignore[attr-defined]
  return err


@dataclass(frozen=True, slots=True)
class UnbookedInPeriod:
  # Never triaged: is_business IS NULL AND is_ignored = false.
  untriaged: int
  # Triaged as a business event but anchored to no verifikat at all.
  business_unbooked: int


async def count_unbooked_in_period(session: AsyncSession, company_id: UUID | str, period_start: str, period_end: str) -> UnbookedInPeriod:
  """The bank transactions in [period_start, period_end] that a period lock would strand. Raises on any query
  failure so the caller can fail closed."""
  counts = await banking.count_unbooked_bank_transactions(session, company_id, from_date=period_start, to_date=period_end)
  return UnbookedInPeriod(untriaged=counts["untriaged"], business_unbooked=counts["business_unbooked"])


async def _period(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow | None:
  row = (
    (
      await session.execute(
        text("SELECT * FROM fiscal_periods WHERE id = CAST(:id AS text)::uuid AND company_id = :c"), {"id": str(fiscal_period_id), "c": company_id}
      )
    )
    .mappings()
    .one_or_none()
  )
  return pg_row(row) if row is not None else None


async def fetch_period(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow | None:
  """One period of the company, or None. An id that is not a uuid finds nothing (PostgREST's 22P02 answered as a
  failed `.single()`)."""
  try:
    UUID(str(fiscal_period_id))
  except ValueError:
    return None
  return await _period(session, company_id, fiscal_period_id)


async def _update_period(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: str,
  changes: dict[str, Any],
  where: str = "",
  *,
  extra_sets: str = "",
  failure: str,
) -> PeriodRow:
  """UPDATE ... RETURNING * of one period, `.select().single()` as the TS ran it. `changes` are bound values
  (datetimes, booleans, None: never a pg_row's text); `extra_sets` is SQL over the row itself. A refused update
  (inside a savepoint, so the request goes on) or a 0-row one raises PeriodServiceError(f"{failure}: <the
  PostgREST error's message>"), the TS's `Failed to <op> period: ${updateError?.message}`."""
  sets = ", ".join([f"{column} = :{column}" for column in changes] + ([extra_sets] if extra_sets else []))
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text(f"UPDATE fiscal_periods SET {sets} WHERE id = CAST(:id AS text)::uuid AND company_id = :c{where} RETURNING *"),
            {**changes, "id": fiscal_period_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    raise PeriodServiceError(f"{failure}: {pg_error_message(e)}") from e
  if row is None:
    # `.single()` on 0 rows: PostgREST's PGRST116.
    raise PeriodServiceError(f"{failure}: {SINGLE_ROW_MESSAGE}")
  return pg_row(row)


async def _audit(
  session: AsyncSession, *, user_id: UUID | str, company_id: UUID | str, record_id: str, description: str, old_state: Any, new_state: Any
) -> None:
  """recordPeriodDecision: a period decision (unlock, klarmarkera, its undo) in the immutable audit_log, after the
  period row has changed. Accounted wrote it with the service role, its session client having no INSERT policy there;
  here the session itself may insert. Never raises: the change is made, so a failed write must not answer as a failed
  decision. It is logged at error level (warnings never reach the observability sink), so a missing row is alertable."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, description, old_state, new_state)
          VALUES (:u, :c, 'UPDATE', 'fiscal_periods', CAST(:r AS text)::uuid, :d, CAST(:o AS jsonb), CAST(:n AS jsonb))
        """),
        {"u": user_id, "c": company_id, "r": record_id, "d": description, "o": json.dumps(old_state), "n": json.dumps(new_state)},
      )
  except DBAPIError as e:
    code = (database_error_fields(e) or {}).get("code")
    context = {"companyId": str(company_id), "fiscalPeriodId": record_id, "code": code}
    _audit_log.error("audit_log insert failed for a period decision", Exception(pg_error_message(e) or "insert failed"), context)
  except Exception as e:
    _audit_log.error("audit_log insert threw for a period decision", e, {"companyId": str(company_id), "fiscalPeriodId": record_id})


async def get_earliest_fiscal_period_start(session: AsyncSession, company_id: UUID | str) -> str | None:
  """The company's earliest fiscal_periods.period_start (ISO date), or None when no fiscal period exists yet."""
  try:
    async with session.begin_nested():
      start = (
        await session.execute(text("SELECT period_start FROM fiscal_periods WHERE company_id = :c ORDER BY period_start ASC LIMIT 1"), {"c": company_id})
      ).scalar_one_or_none()
  except Exception:
    return None
  return start.isoformat() if start is not None else None


def _breakdown(unbooked: UnbookedInPeriod) -> str:
  parts = [
    f"{unbooked.untriaged} ej hanterade" if unbooked.untriaged > 0 else None,
    f"{unbooked.business_unbooked} markerade som affärshändelse men utan verifikat" if unbooked.business_unbooked > 0 else None,
  ]
  return ", ".join(p for p in parts if p)


async def lock_period(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow:
  """Lock a fiscal period: prevents new journal entries from being posted. Requires: period exists, belongs to
  company, not already locked/closed, and no bank transaction in it still owes a verifikation."""
  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    raise _coded("PERIOD_NOT_FOUND", "Fiscal period not found")
  if period["is_closed"]:
    raise _coded("PERIOD_ALREADY_CLOSED", "Period is already closed")
  if period["locked_at"]:
    raise _coded("PERIOD_LOCK_ALREADY_LOCKED", "Period is already locked")

  assert_no_unfinished_sie_import(period, "lock")

  # Refuse to lock while the period still holds bank transactions that would be stranded (BFL 5 kap 2 §). Hard
  # block, fail closed when the guard cannot run.
  try:
    unbooked = await count_unbooked_in_period(session, company_id, period["period_start"], period["period_end"])
  except Exception as err:
    log.error(
      "unbooked-transaction guard failed, refusing to lock",
      companyId=str(company_id),
      fiscalPeriodId=str(fiscal_period_id),
      reason=str(err),
    )
    raise PeriodServiceError("Kunde inte kontrollera obokförda banktransaktioner i perioden. Perioden lämnas olåst. Försök igen.") from err

  blocking_count = unbooked.untriaged + unbooked.business_unbooked
  if blocking_count > 0:
    # Coded, so every door answers PERIOD_HAS_UNBOOKED_TRANSACTIONS with this sentence. The infra failure above
    # carries no code on purpose: an unreachable database must not send an agent off booking transactions.
    raise user_facing(
      PeriodServiceError(
        f"Kan inte låsa period: {blocking_count} banktransaktion(er) i perioden saknar bokföring "
        + f"({_breakdown(unbooked)}). Alla affärstransaktioner måste vara bokförda innan perioden låses. "
        + "Gå till Transaktioner, bokför dem eller markera dem som privata eller ignorerade, och lås perioden därefter."
      ),
      "PERIOD_HAS_UNBOOKED_TRANSACTIONS",
    )

  try:
    updated = await _update_period(session, company_id, str(fiscal_period_id), {"locked_at": datetime.now(UTC)}, failure="Failed to lock period")
  except PeriodServiceError as err:
    refusal = sie_hold_refusal(str(err), period["name"], "lock")
    if refusal is None:
      raise
    raise refusal from err

  await event_bus.emit(event(PeriodLocked(period=updated, company_id=str(company_id), user_id=str(user_id))), session=session)
  return updated


async def unlock_period(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow:
  """Unlock a fiscal period: clears `locked_at` so new entries can be posted. Requires: period exists, belongs to
  company, is currently locked, not closed. Written to the immutable audit_log (BFNAR 2013:2 p. 9.16)."""
  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    raise _coded("PERIOD_NOT_FOUND", "Fiscal period not found")
  if period["is_closed"]:
    raise _coded("PERIOD_UNLOCK_CLOSED", "Cannot unlock a closed period")
  if not period["locked_at"]:
    raise _coded("PERIOD_UNLOCK_NOT_LOCKED", "Period is not locked")

  prior_locked_at = period["locked_at"]
  updated = await _update_period(session, company_id, str(fiscal_period_id), {"locked_at": None}, failure="Failed to unlock period")

  await _audit(
    session,
    user_id=user_id,
    company_id=company_id,
    record_id=str(fiscal_period_id),
    description=f"Period unlocked: {updated['name']} ({updated['period_start']} to {updated['period_end']})",
    old_state={"locked_at": prior_locked_at},
    new_state={"locked_at": None},
  )
  await event_bus.emit(event(PeriodUnlocked(period=updated, company_id=str(company_id), user_id=str(user_id))), session=session)
  return updated


async def close_period(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow:
  """Close a fiscal period permanently. Requires: period is locked AND closing_entry_id is set (year-end first)."""
  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    raise PeriodServiceError("Fiscal period not found")
  if period["is_closed"]:
    raise PeriodServiceError("Period is already closed")
  if not period["locked_at"]:
    raise PeriodServiceError("Period must be locked before closing")
  if not period["closing_entry_id"]:
    raise PeriodServiceError("Year-end closing must be executed before closing the period")

  assert_no_unfinished_sie_import(period, "close")

  try:
    return await _update_period(
      session, company_id, str(fiscal_period_id), {"is_closed": True, "closed_at": datetime.now(UTC)}, failure="Failed to close period"
    )
  except PeriodServiceError as err:
    refusal = sie_hold_refusal(str(err), period["name"], "close")
    if refusal is None:
      raise
    raise refusal from err


# Max journal_entry ids per line-count query (Accounted's `.in()` URL bound; kept so the early exit is the same).
RESULT_LINE_CHECK_CHUNK_SIZE = 100


@dataclass(frozen=True, slots=True)
class _PeriodLedgerShape:
  # Number of journal entries dated inside the period, any source_type.
  entry_count: int
  # Whether any of their lines sits on a result account (BAS class 3-8).
  has_result_lines: bool


async def _inspect_period_ledger(session: AsyncSession, company_id: UUID | str, period_start: str, period_end: str) -> _PeriodLedgerShape:
  """How much bookkeeping the period holds and whether any of it sits on a result account (BAS class 3-8). Raises on
  any query error so the caller fails closed."""
  ids = (
    (
      await session.execute(
        text(
          "SELECT id FROM journal_entries WHERE company_id = :c"
          + " AND entry_date >= CAST(:s AS text)::date AND entry_date <= CAST(:e AS text)::date ORDER BY id ASC"
        ),
        {"c": company_id, "s": period_start, "e": period_end},
      )
    )
    .scalars()
    .all()
  )
  for i in range(0, len(ids), RESULT_LINE_CHECK_CHUNK_SIZE):
    chunk = list(ids[i : i + RESULT_LINE_CHECK_CHUNK_SIZE])
    # Account numbers are strings: text comparisons on the BAS class digit, classes 3-8 sort at or above '3' and
    # below '9'.
    count = (
      await session.execute(
        text("SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids) AND account_number >= '3' AND account_number < '9'"),
        {"ids": chunk},
      )
    ).scalar_one()
    if count > 0:
      return _PeriodLedgerShape(entry_count=len(ids), has_result_lines=True)
  return _PeriodLedgerShape(entry_count=len(ids), has_result_lines=False)


async def assert_period_externally_closable(session: AsyncSession, company_id: UUID | str, period: PeriodRow) -> None:
  """Every refusal mark_period_closed_externally applies before it writes, run against a fetched period. Read-only,
  so the klarmarkera dry run answers exactly what the commit will."""
  fiscal_period_id = period["id"]

  if period["is_closed"]:
    raise _coded("FISCAL_PERIOD_CLOSE_EXTERNAL_ALREADY_CLOSED", "Period is already closed")
  if period["closing_entry_id"]:
    raise _coded("FISCAL_PERIOD_CLOSE_EXTERNAL_HAS_CLOSING_ENTRY", "Period has a closing entry in Accounted: use the normal year-end close instead")

  assert_no_unfinished_sie_import(period, "mark_closed")

  if period["period_end"] > today_iso_utc():
    raise _coded("FISCAL_PERIOD_CLOSE_EXTERNAL_NOT_ENDED", "Cannot mark a period that has not ended yet as closed")

  # Klarmarkera exists for MIGRATED years: SIE-imported verifikat, no verifikat at all, or native balance-sheet-only
  # verifikat whose next period already carries the IB.
  try:
    async with session.begin_nested():
      imported_count = (
        await session.execute(
          text("""
            SELECT count(*) FROM journal_entries
            WHERE company_id = :c AND source_type = 'import' AND entry_date >= CAST(:s AS text)::date AND entry_date <= CAST(:e AS text)::date
          """),
          {"c": company_id, "s": period["period_start"], "e": period["period_end"]},
        )
      ).scalar_one()
  except Exception as err:
    raise user_facing(PeriodServiceError("Kunde inte kontrollera periodens verifikat. Försök igen."), "FISCAL_PERIOD_CLOSE_EXTERNAL_CHECK_FAILED") from err
  if imported_count == 0:
    try:
      async with session.begin_nested():
        ledger = await _inspect_period_ledger(session, company_id, period["period_start"], period["period_end"])
    except Exception as err:
      raise user_facing(PeriodServiceError("Kunde inte kontrollera periodens verifikat. Försök igen."), "FISCAL_PERIOD_CLOSE_EXTERNAL_CHECK_FAILED") from err
    if ledger.has_result_lines:
      raise user_facing(
        PeriodServiceError(
          "Perioden innehåller resultatkonton (3000-8999) bokförda i Accounted och inga importerade verifikat. "
          + "Använd det vanliga årsbokslutet i stället, så att årets resultat förs över."
        ),
        "FISCAL_PERIOD_CLOSE_EXTERNAL_NATIVE_BOOKKEEPING",
      )
    if ledger.entry_count > 0:
      next_period = await find_next_period(session, company_id, fiscal_period_id)
      if not (next_period or {}).get("opening_balance_entry_id"):
        raise user_facing(
          PeriodServiceError(
            "Perioden innehåller bokföring skapad i Accounted och nästa räkenskapsår saknar ingående balanser. "
            + "Använd det vanliga årsbokslutet i stället, så förs balanserna över."
          ),
          "FISCAL_PERIOD_CLOSE_EXTERNAL_NATIVE_BOOKKEEPING",
        )

  # Same stranding guard as lock_period; fail closed if it cannot run.
  try:
    unbooked = await count_unbooked_in_period(session, company_id, period["period_start"], period["period_end"])
  except Exception as err:
    log.error(
      "unbooked-transaction guard failed, refusing to close externally",
      companyId=str(company_id),
      fiscalPeriodId=str(fiscal_period_id),
      reason=str(err),
    )
    raise user_facing(
      PeriodServiceError("Kunde inte kontrollera obokförda banktransaktioner i perioden. Perioden lämnas öppen. Försök igen."),
      "FISCAL_PERIOD_CLOSE_EXTERNAL_CHECK_FAILED",
    ) from err

  blocking_count = unbooked.untriaged + unbooked.business_unbooked
  if blocking_count > 0:
    raise user_facing(
      PeriodServiceError(
        f"Kan inte klarmarkera period: {blocking_count} banktransaktion(er) i perioden saknar bokföring "
        + f"({_breakdown(unbooked)}). Alla affärstransaktioner måste vara bokförda innan perioden stängs. "
        + "Gå till Transaktioner, bokför dem eller markera dem som privata eller ignorerade, och klarmarkera därefter."
      ),
      "PERIOD_HAS_UNBOOKED_TRANSACTIONS",
    )


async def mark_period_closed_externally(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow:
  """Klarmarkera: mark a fiscal period as closed in a previous bookkeeping system. Sets locked_at too (when
  missing) and writes the immutable audit_log entry (BFNAR 2013:2 p. 9.16)."""
  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    raise _coded("PERIOD_NOT_FOUND", "Fiscal period not found")

  await assert_period_externally_closable(session, company_id, period)

  now = datetime.now(UTC)
  # TOCTOU guard: a concurrent normal close makes this a 0-row update.
  try:
    updated = await _update_period(
      session,
      company_id,
      str(fiscal_period_id),
      {"is_closed": True, "closed_at": now, "closed_externally": True},
      " AND is_closed = false",
      # `period.locked_at ?? now`: an already-locked year keeps its lock time.
      extra_sets="locked_at = COALESCE(locked_at, :closed_at)",
      failure="Failed to mark period as externally closed",
    )
  except PeriodServiceError as err:
    refusal = sie_hold_refusal(str(err), period["name"], "mark_closed")
    if refusal is None:
      raise
    raise refusal from err

  await _audit(
    session,
    user_id=user_id,
    company_id=company_id,
    record_id=str(fiscal_period_id),
    description=f"Period marked as closed in previous system: {updated['name']} ({updated['period_start']} to {updated['period_end']})",
    old_state={"is_closed": False, "closed_at": None, "locked_at": period["locked_at"]},
    new_state={"is_closed": True, "closed_at": updated["closed_at"], "closed_externally": True, "locked_at": updated["locked_at"]},
  )
  return updated


async def reopen_externally_closed_period(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, fiscal_period_id: UUID | str) -> PeriodRow:
  """Undo klarmarkera: reopen (and unlock) a period mark_period_closed_externally closed, only while that close is
  still the klarmarkera one. Written to the immutable audit_log (BFNAR 2013:2 kap. 8)."""
  period = await fetch_period(session, company_id, fiscal_period_id)
  if period is None:
    raise _coded("PERIOD_NOT_FOUND", "Fiscal period not found")
  if not period["is_closed"]:
    raise _coded("PERIOD_REOPEN_NOT_CLOSED", "Period is not closed")
  if not period["closed_externally"] or period["closing_entry_id"]:
    raise _coded("PERIOD_REOPEN_NOT_EXTERNAL", "Period was closed with a year-end run in Accounted and cannot be reopened here")

  updated = await _update_period(
    session,
    company_id,
    str(fiscal_period_id),
    {"is_closed": False, "closed_at": None, "closed_externally": False, "locked_at": None},
    " AND is_closed = true AND closed_externally = true AND closing_entry_id IS NULL",
    failure="Failed to reopen period",
  )

  await _audit(
    session,
    user_id=user_id,
    company_id=company_id,
    record_id=str(fiscal_period_id),
    description=f"Period reopened, previous-system close undone: {updated['name']} ({updated['period_start']} to {updated['period_end']})",
    old_state={"is_closed": True, "closed_at": period["closed_at"], "closed_externally": True, "locked_at": period["locked_at"]},
    new_state={"is_closed": False, "closed_at": None, "closed_externally": False, "locked_at": None},
  )
  # The lock is gone too, so listeners see the same transition as a plain unlock.
  await event_bus.emit(event(PeriodUnlocked(period=updated, company_id=str(company_id), user_id=str(user_id))), session=session)
  return updated


async def create_next_period(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, current_period_id: UUID | str) -> PeriodRow:
  """createNextPeriod (ported early by bookkeeping.api.01 for the year-end close): insert the twelve-month period that
  follows the current one, named "Räkenskapsår 2025" or "Räkenskapsår 2025/2026", chained through previous_period_id. Raises with the TS's
  messages when the current period is missing, the duration is invalid, a period overlaps or the insert fails."""
  current = await fetch_period(session, company_id, current_period_id)
  if current is None:
    raise PeriodServiceError("Current fiscal period not found")

  year = next_fiscal_year_range(current["period_end"])
  next_start, next_end = year["start"], year["end"]
  duration_error = validate_period_duration(next_start, next_end, is_first_period=False)
  if duration_error:
    raise PeriodServiceError(duration_error)

  try:
    async with session.begin_nested():
      overlapping = (
        await session.execute(
          text("""
            SELECT id FROM fiscal_periods
             WHERE company_id = :c AND period_start <= CAST(:e AS text)::date AND period_end >= CAST(:s AS text)::date
             LIMIT 1
          """),
          {"c": str(company_id), "s": next_start, "e": next_end},
        )
      ).all()
  except DBAPIError:
    overlapping = []
  if overlapping:
    raise PeriodServiceError("Next fiscal period already exists or overlaps with an existing period")

  # The Swedish name of every other door that creates a year: it prints in the årsredovisning.
  name = fiscal_year_name(next_start, next_end)

  try:
    async with session.begin_nested():
      inserted = (
        (
          await session.execute(
            text("""
              INSERT INTO fiscal_periods (company_id, user_id, name, period_start, period_end, previous_period_id)
              VALUES (:c, CAST(:u AS text)::uuid, :n, CAST(:s AS text)::date, CAST(:e AS text)::date, CAST(:p AS text)::uuid)
              RETURNING *
            """),
            {"c": str(company_id), "u": str(user_id), "n": name, "s": next_start, "e": next_end, "p": str(current_period_id)},
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    raise PeriodServiceError(f"Failed to create next period: {pg_error_message(e)}") from e
  new_period = pg_row(inserted)

  # Heal the chain across the gap this period fills: the year starting the day after it now follows it, whatever it was
  # linked to before. Best-effort.
  try:
    async with session.begin_nested():
      mischained = (
        await session.execute(
          text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = CAST(:s AS text)::date"),
          {"c": str(company_id), "s": add_days_iso(next_end, 1)},
        )
      ).all()
  except DBAPIError:
    mischained = []
  if mischained:
    successor_ids = [str(row[0]) for row in mischained]
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE fiscal_periods SET previous_period_id = CAST(:n AS text)::uuid WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c"),
          {"n": new_period["id"], "ids": successor_ids, "c": str(company_id)},
        )
    except DBAPIError as e:
      log.error(
        "failed to relink successor onto the newly created period",
        error=pg_error_message(e),
        companyId=str(company_id),
        newPeriodId=new_period["id"],
        successorIds=successor_ids,
      )

  return new_period


async def find_next_period(session: AsyncSession, company_id: UUID | str, current_period_id: UUID | str) -> PeriodRow | None:
  """The fiscal period after the given one, without creating it: the previous_period_id chain when it is
  date-adjacent, else the period starting the day after the current one ends. None when there is none."""
  current = await fetch_period(session, company_id, current_period_id)
  if current is None:
    return None

  try:
    async with session.begin_nested():
      chained_rows = (
        (
          await session.execute(
            text("SELECT * FROM fiscal_periods WHERE company_id = :c AND previous_period_id = CAST(:p AS text)::uuid"),
            {"c": company_id, "p": str(current_period_id)},
          )
        )
        .mappings()
        .all()
      )
  except Exception:
    chained_rows = []
  # `.maybeSingle()`: more than one row is an error, read as no row.
  chained = pg_row(chained_rows[0]) if len(chained_rows) == 1 else None

  expected_start = add_days_iso(current["period_end"], 1)
  if chained is not None:
    if chained["period_start"] == expected_start:
      return chained
    log.warning(
      "fiscal period chain is not date-adjacent: ignoring previous_period_id link",
      companyId=str(company_id),
      currentPeriodId=str(current_period_id),
      chainedPeriodId=chained["id"],
      expectedStart=expected_start,
      chainedStart=chained["period_start"],
    )

  try:
    async with session.begin_nested():
      by_date = (
        (
          await session.execute(
            text("SELECT * FROM fiscal_periods WHERE company_id = :c AND period_start = CAST(:s AS text)::date"), {"c": company_id, "s": expected_start}
          )
        )
        .mappings()
        .all()
      )
  except Exception:
    by_date = []
  return pg_row(by_date[0]) if len(by_date) == 1 else None


def pick_previous_fiscal_period(current: Mapping[str, Any], periods: Sequence[PeriodRow]) -> PeriodRow | None:
  """The räkenskapsår immediately before `current` (period_start, previous_period_id), out of rows the caller already
  holds: the period ending the day before `current` starts, the link picking it only when it is date-adjacent. None
  when no period ends that day: an earlier year across a gap is never the previous year, because its UB is not this
  year's IB (ÅRL 2 kap. 4 § p. 7)."""
  expected_end = add_days_iso(current["period_start"], -1)
  link = current.get("previous_period_id")
  adjacent = [p for p in periods if p["period_end"] == expected_end]
  return next((p for p in adjacent if link and p["id"] == link), adjacent[0] if adjacent else None)


async def resolve_previous_fiscal_period(session: AsyncSession, company_id: UUID | str, current: Mapping[str, Any]) -> PeriodRow | None:
  """pick_previous_fiscal_period against the database: the whole row where the TS took its columns. Raises on a failed
  read: a comparison year that silently disappears looks like a first year."""
  expected_end = add_days_iso(current["period_start"], -1)
  try:
    async with session.begin_nested():
      if current.get("previous_period_id"):
        linked = await _period(session, company_id, current["previous_period_id"])
        if linked is not None and linked["period_end"] == expected_end:
          return linked
      by_date = (
        (
          await session.execute(
            text("SELECT * FROM fiscal_periods WHERE company_id = :c AND period_end = CAST(:e AS text)::date LIMIT 1"), {"c": company_id, "e": expected_end}
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    raise PeriodServiceError(f"Failed to read the previous fiscal year: {pg_error_message(e)}") from e
  return pg_row(by_date) if by_date is not None else None


type PeriodStatusValue = Literal["open", "locked", "closed"]


@dataclass(frozen=True, slots=True)
class PeriodStatusForDate:
  period_id: str | None
  status: PeriodStatusValue
  # For `locked`: the period's locked_at or the company-wide bookkeeping_locked_through; None otherwise.
  lock_date: str | None
  # True when the lock lookup itself failed; `status` is then `locked` (fail closed).
  lookup_failed: bool | None = None


def _period_lookup_failed(company_id: UUID | str, date: str, stage: str, error: Any) -> PeriodStatusForDate:
  log.error("period status lookup failed, failing closed", companyId=str(company_id), date=date, stage=stage, reason=str(error))
  return PeriodStatusForDate(period_id=None, status="locked", lock_date=None, lookup_failed=True)


async def resolve_period_status_for_date(session: AsyncSession, company_id: UUID | str, date: str) -> PeriodStatusForDate:
  """Can a verifikation with this entry_date be posted right now? The company-wide bookkeeping_locked_through, then
  the fiscal period covering the date. Fails CLOSED: a failed lookup reports `locked` with lookup_failed."""
  # Layer 1: company-wide lock date.
  try:
    async with session.begin_nested():
      settings_rows = (await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})).all()
    if len(settings_rows) > 1:
      raise ValueError(SINGLE_ROW_MESSAGE)
  except Exception as e:
    return _period_lookup_failed(company_id, date, "company_settings", e)
  lock_through = pg_value(settings_rows[0][0]) if settings_rows else None
  if lock_through and date <= lock_through:
    # The covering period, for widget greying; a failure here only costs the period_id.
    try:
      async with session.begin_nested():
        covering = (
          await session.execute(
            text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start <= CAST(:d AS text)::date AND period_end >= CAST(:d AS text)::date"),
            {"c": company_id, "d": date},
          )
        ).all()
    except Exception:
      covering = []
    return PeriodStatusForDate(period_id=str(covering[0][0]) if len(covering) == 1 else None, status="locked", lock_date=lock_through)

  # Layer 2: fiscal period status.
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(
              "SELECT id, is_closed, locked_at FROM fiscal_periods"
              + " WHERE company_id = :c AND period_start <= CAST(:d AS text)::date AND period_end >= CAST(:d AS text)::date"
            ),
            {"c": company_id, "d": date},
          )
        )
        .mappings()
        .all()
      )
    if len(rows) > 1:
      raise ValueError(SINGLE_ROW_MESSAGE)
  except Exception as e:
    return _period_lookup_failed(company_id, date, "fiscal_periods", e)

  if not rows:
    # No covering period: open at this layer; the engine's ensure-period helper creates one on write.
    return PeriodStatusForDate(period_id=None, status="open", lock_date=None)
  period = pg_row(rows[0])
  if period["is_closed"]:
    return PeriodStatusForDate(period_id=period["id"], status="closed", lock_date=None)
  if period["locked_at"]:
    return PeriodStatusForDate(period_id=period["id"], status="locked", lock_date=period["locked_at"])
  return PeriodStatusForDate(period_id=period["id"], status="open", lock_date=None)
