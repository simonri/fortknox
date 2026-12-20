"""What to do when the period lock holds a document's row (port of src/lib/documents/locked-period.ts, ported early by
documents.api.01 for the classifier).

enforce_period_lock_documents (migration 20240101000017, never changed) refuses every update of a document whose entry
sits in a closed or locked fiscal period, not only a change of the link. So two things never land on such a row: the
read stamp after its pages were stored, and the type a person or the model set. The pages and the classification are
stored beside the row, so readers look there, the way document_integrity_checks keeps the integrity stamp beside the
row for the same reason (20260901130000). The folder functions do the same in SQL (arkiv_document_rows), so a folder
and its rows agree.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.read_in_slices import ID_READ_CHUNK
from api.common.db_error import db_error
from api.common.errors import is_period_lock_refusal as is_period_lock_refusal
from api.common.logger import create_logger
from api.documents import repository

log = create_logger("documents/locked-period")

# is_period_lock_refusal, re-exported: the lock refusal, the one that is not an error for a read stamp or a type. Read
# from the database's own refusal table (api.common.errors, the port of lib/errors/get-structured-error.ts).


def is_booked_row(d: dict[str, Any]) -> bool:
  return bool(d.get("journal_entry_id") or d.get("journal_entry_line_id"))


async def has_stored_pages(session: AsyncSession, document_id: UUID | str) -> bool:
  """Pages already stored although the stamp never landed: reading again would only spend the model again."""
  try:
    count = (await session.execute(text("SELECT count(*) FROM document_pages WHERE document_id = :d"), {"d": str(document_id)})).scalar_one()
  except Exception as e:
    raise RuntimeError(f"pages lookup failed: {e}") from e
  return (count or 0) > 0


async def fill_type_from_classification(session: AsyncSession, rows: list[dict[str, Any]], *, strict: bool = False) -> list[dict[str, Any]]:
  """Fills the type of every booked row that has none from its current classification, in place. Best effort: a
  failed lookup leaves the rows as they are and is logged, since a list is better untyped than absent. With `strict`, a
  failed lookup raises instead (dbError(error, 'classification lookup failed')): for an answer whose type must agree
  with a filter on it or with a preview pinned to it (the v1 list, a dry run)."""
  ids = [str(r["id"]) for r in rows if r.get("doc_type") is None and is_booked_row(r)]
  if not ids:
    return rows
  # In slices of ID_READ_CHUNK, as the TS read them (its ids travelled in a GET query string).
  type_of: dict[str, Any] = {}
  for start in range(0, len(ids), ID_READ_CHUNK):
    fetched = await repository.fetch(
      session,
      "SELECT document_id, doc_type FROM document_classifications WHERE document_id = ANY(CAST(:ids AS uuid[])) AND is_current = true",
      {"ids": ids[start : start + ID_READ_CHUNK]},
    )
    if fetched.error is not None:
      if strict:
        raise db_error(fetched.error, "classification lookup failed")
      log.warn("classification lookup failed", {"documents": len(ids), "reason": fetched.error.get("message")})
      return rows
    for c in fetched.rows:
      type_of[str(c["document_id"])] = c["doc_type"]
  for r in rows:
    if r.get("doc_type") is None and str(r["id"]) in type_of:
      r["doc_type"] = type_of[str(r["id"])]
  return rows


# EFFECTIVE_TYPE_JOIN ('type_match:document_classifications()') was the column-less embed the PostgREST filters below
# tested; in SQL the same test is an EXISTS on the document's current classification.
_CURRENT_CLASSIFICATION = (
  "SELECT 1 FROM document_classifications type_match WHERE type_match.document_id = document_attachments.id AND type_match.is_current = true"
)


def where_effective_type(types: list[str] | tuple[str, ...] | None, params: dict[str, Any], *, param: str = "effective_types") -> str:
  """whereEffectiveType: the ` AND ...` condition that narrows a document_attachments query to the documents whose
  type is one of `types`, or, for None, to the ones with none. The type is the one readers show
  (fill_type_from_classification above, arkiv_document_rows in SQL): the row's, else, for a booked document, its current
  classification's. A filter on the row alone would miss a booked document typed after its period closed, and list it
  as untyped while the same page shows its type."""
  booked = "(journal_entry_id IS NOT NULL OR journal_entry_line_id IS NOT NULL)"
  if types is None:
    # No type on the row, and no current classification that types it as a booked document.
    return f" AND doc_type IS NULL AND (NOT EXISTS ({_CURRENT_CLASSIFICATION}) OR NOT {booked})"
  params[param] = list(types)
  return (
    f" AND (doc_type = ANY(CAST(:{param} AS text[]))"
    + f" OR (doc_type IS NULL AND EXISTS ({_CURRENT_CLASSIFICATION} AND type_match.doc_type = ANY(CAST(:{param} AS text[]))) AND {booked}))"
  )
