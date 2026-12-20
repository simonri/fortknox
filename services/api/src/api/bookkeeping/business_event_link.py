"""The posting port's link from a draft verifikat to its business event (port of
src/lib/bookkeeping/business-event-link.ts, bookkeeping.api.14; ported early by bookkeeping.delta.20, whose
create_draft_entry and reverse_entry write it).

The link is written right after the draft header and before commit_journal_entry draws a voucher number, so a failed
link costs no number. 'log' (shadow mode): a refused link is a warning and the posting goes ahead. 'abort' (strict):
the caller cancels the draft and stops. A missing table (the migration has not run) is a success with no link.
"""

from dataclasses import dataclass
from typing import Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message

log = structlog.get_logger("bookkeeping.business-event-link")

type BusinessEventEntryRole = Literal["produced", "reversal", "correction"]


class BusinessEventLink(TypedDict):
  id: str
  role: BusinessEventEntryRole
  onFailure: Literal["log", "abort"]


class SqlBusinessEventLink(TypedDict):
  """The ids by position of the drafts a posting function writes (None: that draft has no event), and the mode."""

  ids: list[str | None]
  mode: Literal["shadow", "strict"]


@dataclass(frozen=True, slots=True)
class LinkBusinessEventResult:
  ok: bool
  linked: bool = False
  message: str | None = None
  code: str | None = None


def is_missing_table_error(code: str | None) -> bool:
  """business_event_entries does not exist yet (42P01; PostgREST's PGRST205)."""
  return code in ("42P01", "PGRST205")


async def link_business_event_to_draft(
  session: AsyncSession, company_id: UUID | str, journal_entry_id: str, link: BusinessEventLink
) -> LinkBusinessEventResult:
  """Insert the business_event_entries row. The answer says whether the posting may go ahead."""
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          "INSERT INTO business_event_entries (business_event_id, journal_entry_id, company_id, role)"
          + " VALUES (CAST(:e AS uuid), CAST(:j AS uuid), CAST(:c AS uuid), :r)"
        ),
        {"e": link["id"], "j": journal_entry_id, "c": str(company_id), "r": link["role"]},
      )
  except DBAPIError as e:
    code, message = pg_error_code(e), pg_error_message(e)
  else:
    return LinkBusinessEventResult(ok=True, linked=True)
  if is_missing_table_error(code):
    return LinkBusinessEventResult(ok=True, linked=False)
  if link["onFailure"] == "log":
    log.warning(
      "business event link not written (shadow); the posting goes ahead without it",
      companyId=str(company_id),
      entityType="journal_entry",
      entityId=journal_entry_id,
      businessEventId=link["id"],
      pgCode=code,
      error=message,
    )
    return LinkBusinessEventResult(ok=True, linked=False)
  return LinkBusinessEventResult(ok=False, message=message or "business event link failed", code=code)
