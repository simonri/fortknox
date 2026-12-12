"""The archive's folder queries (db_objects: documents, python_service): the RPCs `arkiv_document_page` and
`arkiv_document_type_counts` and their helper `arkiv_document_rows`, ported from their SQL in
schema/accounted_public_schema.sql (migration 20261112214301, the archive read in one pass). arkiv's routes
(GET /arkiv/documents, GET /arkiv/documents/folders) call them.

The statements stay SQL so the date test (`~ '^\\d{4}-\\d{2}-\\d{2}'`), `to_char`, `AT TIME ZONE 'UTC'` and the
MATERIALIZED plan shape behave as they did. `arkiv_document_rows` is the one home of the effective-type rule (a booked
row with no type of its own takes its current classification's type, since the period lock keeps the type off a locked
row, locked_period.py) and of the document-date rule; both callers select from it.
"""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type FolderMode = Literal["in", "not_in", "untyped", "booked"]


def _document_rows(with_day: str) -> str:
  """arkiv_document_rows(p_company_id, p_with_day): the company's archive rows `(id, created_at, doc_type, booked,
  doc_day)`. `doc_day` is an invoice or receipt's own date when it reads as one, else the verifikat's date, else the
  upload day (UTC); it is NULL only when `with_day` is false. The verifikat dates come from one range scan of the
  company's entries once it has 2 000 booked documents, a probe per document below that."""
  return rf"""
    WITH docs AS MATERIALIZED (
      SELECT d.id,
             d.created_at,
             d.journal_entry_id,
             d.journal_entry_line_id,
             (d.journal_entry_id IS NOT NULL OR d.journal_entry_line_id IS NOT NULL) AS booked,
             COALESCE(d.doc_type, c.doc_type) AS doc_type,
             CASE
               WHEN {with_day} IS NOT FALSE AND COALESCE(d.doc_type, c.doc_type) IN ('receipt', 'supplier_invoice', 'customer_invoice')
                 THEN d.extracted_data -> 'invoice' ->> 'invoiceDate'
             END AS invoice_date
      FROM document_attachments d
      LEFT JOIN document_classifications c
        ON c.document_id = d.id
       AND c.is_current
       AND c.company_id = CAST(:company_id AS uuid)
       AND d.doc_type IS NULL
       AND (d.journal_entry_id IS NOT NULL OR d.journal_entry_line_id IS NOT NULL)
      WHERE d.company_id = CAST(:company_id AS uuid)
        AND d.admission_state IN ('admitted', 'held')
        AND (d.mime_type IS NULL OR d.mime_type NOT IN ('application/xml', 'text/xml', 'application/json'))
    ),
    entry_dates AS MATERIALIZED (
      SELECT e.id, e.entry_date
      FROM journal_entries e
      WHERE {with_day} IS NOT FALSE
        AND e.company_id = CAST(:company_id AS uuid)
        AND (SELECT count(*) FROM docs WHERE docs.journal_entry_id IS NOT NULL) >= 2000
    )
    SELECT d.id,
           d.created_at,
           d.doc_type,
           d.booked,
           CASE
             WHEN {with_day} IS FALSE THEN NULL
             WHEN d.invoice_date ~ '^\d{{4}}-\d{{2}}-\d{{2}}' THEN left(d.invoice_date, 10)
             ELSE to_char(
               COALESCE(
                 CASE
                   WHEN d.journal_entry_id IS NOT NULL THEN
                     COALESCE(ed.entry_date, (SELECT e.entry_date FROM journal_entries e WHERE e.id = d.journal_entry_id))
                   WHEN d.journal_entry_line_id IS NOT NULL THEN
                     (SELECT e.entry_date FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id WHERE l.id = d.journal_entry_line_id)
                 END,
                 (d.created_at AT TIME ZONE 'UTC')::date
               ),
               'YYYY-MM-DD'
             )
           END AS doc_day
    FROM docs d
    LEFT JOIN entry_dates ed ON ed.id = d.journal_entry_id
  """


_PAGE_SQL = f"""
  SELECT r.id, r.doc_day
  FROM ({_document_rows("true")}) r
  WHERE CASE CAST(:mode AS text)
      WHEN 'in' THEN r.doc_type = ANY (CAST(:types AS text[]))
      WHEN 'not_in' THEN r.doc_type IS NOT NULL AND NOT (r.doc_type = ANY (coalesce(CAST(:types AS text[]), '{{}}')))
      WHEN 'untyped' THEN r.doc_type IS NULL AND NOT r.booked
      WHEN 'booked' THEN r.doc_type IS NULL AND r.booked
      ELSE false
    END
    AND (CAST(:year AS integer) IS NULL OR left(r.doc_day, 4) = CAST(CAST(:year AS integer) AS text))
  ORDER BY r.doc_day DESC, r.created_at DESC, r.id
  OFFSET greatest(0, coalesce(CAST(:offset AS integer), 0))
  LIMIT least(greatest(1, coalesce(CAST(:limit AS integer), 25)), 200)
"""

_COUNTS_SQL = f"""
  SELECT r.doc_type, r.booked, count(*) AS n
  FROM ({_document_rows("(CAST(:year AS integer) IS NOT NULL)")}) r
  WHERE CAST(:year AS integer) IS NULL OR left(r.doc_day, 4) = CAST(CAST(:year AS integer) AS text)
  GROUP BY r.doc_type, r.booked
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
  """Every folder's count over the whole archive (`{doc_type, booked, n}` rows), for the year when given. The dates
  are read only when a year is asked for."""
  result = await session.execute(text(_COUNTS_SQL), {"company_id": str(company_id), "year": year})
  return [dict(r) for r in result.mappings().all()]
