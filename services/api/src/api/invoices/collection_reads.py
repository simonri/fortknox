"""The invoice list's collections column: the collection_open_invoice_ids RPC of migration
20261012030200_collection_cases.sql (db_objects: invoicing, python_service; called by
src/app/(dashboard)/invoices/page.tsx and src/lib/worklist/categories.ts).

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_collection_cases.py).
"""

from typing import Any, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub


class CollectionOpenInvoice(TypedDict):
  invoice_id: UUID
  case_id: UUID
  stage: str
  decision_kind: str | None
  in_collection: bool
  display_name: str


async def collection_open_invoice_ids(session: Any, company_id: UUID) -> list[CollectionOpenInvoice]:
  """The open cases (is_open, submission_status submitted or registered) of a company the caller is a member of, with
  their connection's display_name; in_collection ("Hos inkasso") is stage <> 'invoice_sent'. Another company's id
  answers nothing (the SECURITY INVOKER read under RLS)."""
  raise PortStub("supabase/migrations/20261012030200_collection_cases.sql:collection_open_invoice_ids")
