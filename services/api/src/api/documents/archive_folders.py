"""The archive's folder queries (db_objects: documents, python_service): the RPCs `arkiv_document_page` and
`arkiv_document_type_counts` and their helper `arkiv_document_day`, ported from their SQL in
schema/accounted_public_schema.sql. arkiv's routes (GET /arkiv/documents, GET /arkiv/documents/folders) call them.

The statements stay SQL so the date test (`~ '^\\d{4}-\\d{2}-\\d{2}'`), `to_char` and `AT TIME ZONE 'UTC'` behave as
they did. `arkiv_effective_doc_type` (db_objects: arkiv, python_service, a helper that "moves with them") is written
inline as the CASE it was: a booked row with no type of its own takes its current classification's type, since the
period lock keeps the type off a locked row (locked_period.py).
"""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type FolderMode = Literal["in", "not_in", "untyped", "booked"]


def _document_day(doc_type: str, extracted: str, created_at: str, entry_date: str) -> str:
  """arkiv_document_day(p_doc_type, p_extracted, p_created_at, p_entry_date): an invoice or receipt's own date when it
  reads as one, else the verifikat's date, else the upload day (UTC)."""
  return rf"""
    CASE
      WHEN {doc_type} IN ('receipt', 'supplier_invoice', 'customer_invoice')
        AND ({extracted} -> 'invoice' ->> 'invoiceDate') ~ '^\d{{4}}-\d{{2}}-\d{{2}}'
        THEN left({extracted} -> 'invoice' ->> 'invoiceDate', 10)
      WHEN {entry_date} IS NOT NULL THEN to_char({entry_date}, 'YYYY-MM-DD')
      ELSE to_char({created_at} AT TIME ZONE 'UTC', 'YYYY-MM-DD')
    END
  """


# The archive's rows: admitted or held documents that are not structured archives, each with its effective type (the
# inline arkiv_effective_doc_type), whether a verifikat holds it, and the verifikat's date.
_ROWS = """
  SELECT d.id,
         d.created_at,
         d.extracted_data,
         je.entry_date,
         CASE
           WHEN d.doc_type IS NOT NULL THEN d.doc_type
           WHEN d.journal_entry_id IS NOT NULL OR d.journal_entry_line_id IS NOT NULL
             THEN (SELECT c.doc_type FROM document_classifications c WHERE c.document_id = d.id AND c.is_current)
           ELSE NULL
         END AS doc_type,
         (d.journal_entry_id IS NOT NULL OR d.journal_entry_line_id IS NOT NULL) AS booked
  FROM document_attachments d
  LEFT JOIN journal_entries je
    ON je.id = COALESCE(d.journal_entry_id, (SELECT l.journal_entry_id FROM journal_entry_lines l WHERE l.id = d.journal_entry_line_id))
  WHERE d.company_id = CAST(:company_id AS uuid)
    AND d.admission_state IN ('admitted', 'held')
    AND (d.mime_type IS NULL OR d.mime_type NOT IN ('application/xml', 'text/xml', 'application/json'))
"""

_DAY = _document_day("t.doc_type", "t.extracted_data", "t.created_at", "t.entry_date")

_PAGE_SQL = f"""
  SELECT t.id, {_DAY} AS doc_day
  FROM ({_ROWS}) t
  WHERE CASE CAST(:mode AS text)
      WHEN 'in' THEN t.doc_type = ANY (CAST(:types AS text[]))
      WHEN 'not_in' THEN t.doc_type IS NOT NULL AND NOT (t.doc_type = ANY (coalesce(CAST(:types AS text[]), '{{}}')))
      WHEN 'untyped' THEN t.doc_type IS NULL AND NOT t.booked
      WHEN 'booked' THEN t.doc_type IS NULL AND t.booked
      ELSE false
    END
    AND (CAST(:year AS integer) IS NULL OR left({_DAY}, 4) = CAST(CAST(:year AS integer) AS text))
  ORDER BY doc_day DESC, t.created_at DESC, t.id
  OFFSET greatest(0, coalesce(CAST(:offset AS integer), 0))
  LIMIT least(greatest(1, coalesce(CAST(:limit AS integer), 25)), 200)
"""

_COUNTS_SQL = f"""
  SELECT t.doc_type, t.booked, count(*) AS n
  FROM ({_ROWS}) t
  WHERE CAST(:year AS integer) IS NULL OR left({_DAY}, 4) = CAST(CAST(:year AS integer) AS text)
  GROUP BY t.doc_type, t.booked
"""


async def arkiv_document_page(
  session: AsyncSession,
  company_id: UUID | str,
  mode: FolderMode | str,
  types: list[str] | None,
  year: int | None = None,
  offset: int | None = 0,
  limit: int | None = 25,
) -> list[dict[str, Any]]:
  """One page of a folder (`{id, doc_day}` rows), newest document date first. `mode`: 'in' (the types listed),
  'not_in' (typed, none of them), 'untyped' (no type, loose), 'booked' (no type, on a verifikat); any other mode is
  empty. `limit` is clamped to 1..200 (25 when None), a negative or None `offset` reads from the start."""
  result = await session.execute(text(_PAGE_SQL), {"company_id": str(company_id), "mode": mode, "types": types, "year": year, "offset": offset, "limit": limit})
  return [dict(r) for r in result.mappings().all()]


async def arkiv_document_type_counts(session: AsyncSession, company_id: UUID | str, year: int | None = None) -> list[dict[str, Any]]:
  """Every folder's count over the whole archive (`{doc_type, booked, n}` rows), for the year when given."""
  result = await session.execute(text(_COUNTS_SQL), {"company_id": str(company_id), "year": year})
  return [dict(r) for r in result.mappings().all()]
