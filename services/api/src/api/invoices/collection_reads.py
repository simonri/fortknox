"""The invoice list's collections column: the collection_open_invoice_ids RPC of migration
20261012030200_collection_cases.sql (db_objects: invoicing, python_service; called by
src/app/(dashboard)/invoices/page.tsx and src/lib/worklist/categories.ts).

The SQL ran as the caller under RLS: a signed-in caller (`app.current_user_id()`) reads only the companies it is a member
of, and a context without a user is the API's own worker, the service role's case.
"""

from typing import TypedDict, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class CollectionOpenInvoice(TypedDict):
  invoice_id: UUID
  case_id: UUID
  stage: str
  decision_kind: str | None
  in_collection: bool
  display_name: str


_OPEN_CASES_SQL = text("""
  SELECT c.invoice_id, c.id AS case_id, c.stage, c.decision_kind, c.stage <> 'invoice_sent' AS in_collection, cc.display_name
  FROM collection_cases c
  JOIN collection_connections cc ON cc.id = c.connection_id
  WHERE c.company_id = CAST(:company_id AS uuid)
    AND c.is_open
    AND c.submission_status IN ('submitted', 'registered')
    AND (app.current_user_id() IS NULL
         OR EXISTS (SELECT 1 FROM public.user_company_ids() AS m(id) WHERE m.id = c.company_id))
""")


async def collection_open_invoice_ids(session: AsyncSession, company_id: UUID) -> list[CollectionOpenInvoice]:
  """The open cases (is_open, submission_status submitted or registered) of a company the caller is a member of, with
  their connection's display_name; in_collection ("Hos inkasso") is stage <> 'invoice_sent'. Another company's id
  answers nothing (the SECURITY INVOKER read under RLS)."""
  rows = (await session.execute(_OPEN_CASES_SQL, {"company_id": str(company_id)})).mappings().all()
  return [cast(CollectionOpenInvoice, dict(row)) for row in rows]
