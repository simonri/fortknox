"""What to do when the period lock holds a document's row (port of src/lib/documents/locked-period.ts, ported early by
documents.api.01 for the classifier).

enforce_period_lock_documents (migration 20240101000017, never changed) refuses every update of a document whose entry
sits in a closed or locked fiscal period, not only a change of the link. So two things never land on such a row (prod
2026-09-26: 5 736 documents in 64 companies): the read stamp after its pages were stored, and the type a person or the
model set. The pages and the classification are stored beside the row, so readers look there, the way
document_integrity_checks keeps the integrity stamp beside the row for the same reason (20260901130000). The folder
functions do the same in SQL (arkiv_effective_doc_type), so a folder and its rows agree.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger

log = create_logger("documents/locked-period")


def is_period_lock_refusal(message: str | None) -> bool:
  """The trigger's own words: the one refusal that is not an error for a read stamp or a type."""
  return bool(message) and "locked/closed fiscal period" in (message or "")


def is_booked_row(d: dict[str, Any]) -> bool:
  return bool(d.get("journal_entry_id") or d.get("journal_entry_line_id"))


async def has_stored_pages(session: AsyncSession, document_id: UUID | str) -> bool:
  """Pages already stored although the stamp never landed: reading again would only spend the model again."""
  try:
    count = (await session.execute(text("SELECT count(*) FROM document_pages WHERE document_id = :d"), {"d": str(document_id)})).scalar_one()
  except Exception as e:
    raise RuntimeError(f"pages lookup failed: {e}") from e
  return (count or 0) > 0


async def fill_type_from_classification(session: AsyncSession, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Fills the type of every booked row that has none from its current classification, in place. Best effort: a
  failed lookup leaves the rows as they are and is logged, since a list is better untyped than absent."""
  ids = [str(r["id"]) for r in rows if r.get("doc_type") is None and is_booked_row(r)]
  if not ids:
    return rows
  try:
    result = await session.execute(
      text("SELECT document_id, doc_type FROM document_classifications WHERE document_id = ANY(CAST(:ids AS uuid[])) AND is_current = true"),
      {"ids": ids},
    )
  except Exception as e:
    log.warn("classification lookup failed", {"documents": len(ids), "reason": str(e)})
    return rows
  type_of = {str(c.document_id): c.doc_type for c in result}
  for r in rows:
    if r.get("doc_type") is None and str(r["id"]) in type_of:
      r["doc_type"] = type_of[str(r["id"])]
  return rows
