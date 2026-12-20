"""The `live_journal_entry(p_company_id, p_entry_id)` SQL helper (db_objects python_service, module bookkeeping; ported
early by documents.tests.02, whose document_carried_sek is its first caller)."""

from typing import NamedTuple
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# `FOR v_hop IN 0..10`: the entry itself and ten corrections of it.
_MAX_HOPS = 11


class LiveJournalEntry(NamedTuple):
  """`entry_id`: the posted verifikat that stands for the one asked about, None when there is none. `exhausted`: the
  chain of corrections is longer than any real one."""

  entry_id: UUID | None
  exhausted: bool


async def live_journal_entry(session: AsyncSession, company_id: UUID, entry_id: UUID) -> LiveJournalEntry:
  """The verifikat that carries this one's booking now: itself while posted, else the one live correction of a reversed
  verifikat, followed until a posted one. A reversed verifikat with no correction, or with several, has none."""
  current = entry_id
  seen: set[UUID] = set()
  for _ in range(_MAX_HOPS):
    if current in seen:
      return LiveJournalEntry(None, False)
    seen.add(current)
    status = (
      await session.execute(text("SELECT je.status::text FROM journal_entries je WHERE je.id = :id AND je.company_id = :c"), {"id": current, "c": company_id})
    ).scalar_one_or_none()
    if status == "posted":
      return LiveJournalEntry(current, False)
    if status != "reversed":
      return LiveJournalEntry(None, False)
    corrections = (
      (
        await session.execute(
          text("""
            SELECT je.id FROM journal_entries je
             WHERE je.company_id = :c AND je.correction_of_id = :id AND je.status IN ('posted', 'reversed')
             LIMIT 2
          """),
          {"c": company_id, "id": current},
        )
      )
      .scalars()
      .all()
    )
    if len(corrections) != 1:
      return LiveJournalEntry(None, False)
    current = corrections[0]
  return LiveJournalEntry(None, True)
