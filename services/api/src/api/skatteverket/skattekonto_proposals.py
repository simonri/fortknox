"""Persist the exact-twin proposals of a company's open Skatteverket rows (extensions/general/skatteverket/lib/skattekonto-proposals.ts)."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.reconciliation import db
from api.skatteverket.skattekonto_match import OpenRow, find_match_suggestions_bulk
from api.skatteverket.token_store import written

log = create_logger("skattekonto-proposals")


@dataclass(frozen=True, slots=True)
class RefreshedProposals:
  considered: int = 0
  proposed: int = 0
  cleared: int = 0
  unchanged: int = 0


async def refresh_skattekonto_proposals(session: AsyncSession, company_id: UUID | str, account: str | None = None) -> RefreshedProposals:
  """Recompute suggested_journal_entry_id for every open row, clearing the ones whose candidate stopped qualifying. A proposal is
  never a link: only a click or an approved staged operation moves it into journal_entry_id. Best effort: logs and answers zeros on a
  failure, so it cannot fail the sync it rides on."""
  try:
    async with session.begin_nested():
      stored = await db.rows(
        session,
        """
        SELECT id, transaktionsdatum, transaktionstext, belopp_skatteverket, suggested_journal_entry_id FROM skattekonto_transactions
         WHERE company_id = CAST(:c AS uuid) AND status = 'booked' AND NOT is_ignored AND journal_entry_id IS NULL ORDER BY transaktionsdatum, id
        """,
        {"c": str(company_id)},
      )
  except DBAPIError as e:
    log.warn("proposal refresh: row read failed", {"companyId": str(company_id), "error": pg_error_message(e)})
    return RefreshedProposals()
  if not stored:
    return RefreshedProposals()

  rows = [OpenRow(r["id"], r["transaktionsdatum"], r["belopp_skatteverket"], r["transaktionstext"]) for r in stored]
  suggestions = await find_match_suggestions_bulk(session, company_id, rows, account)
  if suggestions is None:
    # Read as "no candidates", the loop below would clear every stored proposal.
    log.warn("proposal refresh: candidates unreadable, stored proposals kept", {"companyId": str(company_id)})
    return RefreshedProposals()

  now = datetime.now(UTC)
  proposed = cleared = unchanged = 0
  for row in stored:
    suggestion = suggestions.get(row["id"])
    entry_id = suggestion.journal_entry_id if suggestion else None
    if entry_id == row["suggested_journal_entry_id"]:
      unchanged += 1
      continue
    try:
      await written(session, lambda row_id=row["id"], entry_id=entry_id: _store(session, company_id, row_id, entry_id, now))  # type: ignore[misc]
    except DBAPIError as e:
      log.warn("proposal refresh: update failed", {"companyId": str(company_id), "rowId": row["id"], "error": pg_error_message(e)})
      continue
    if entry_id:
      proposed += 1
    else:
      cleared += 1
  return RefreshedProposals(len(stored), proposed, cleared, unchanged)


async def _store(session: AsyncSession, company_id: UUID | str, row_id: str, entry_id: str | None, now: datetime) -> None:
  # A link written since the read wins: never stamp a proposal onto a row that is no longer open.
  await session.execute(
    text("""
      UPDATE skattekonto_transactions SET suggested_journal_entry_id = CAST(:e AS uuid), suggested_at = :at
       WHERE company_id = :c AND id = :id AND journal_entry_id IS NULL
    """),
    {"e": entry_id, "at": now if entry_id else None, "c": company_id, "id": row_id},
  )
