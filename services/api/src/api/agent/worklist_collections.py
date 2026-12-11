"""The Att göra rows of collections: the collection_attention_case_ids RPC (migration
20261012030500_collection_bank_sweep_and_reconcile.sql at the pin; db_objects: platform, python_service; called by
src/lib/worklist/categories.ts and src/components/dashboard/StepItems.tsx).

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_collection_cases.py); agent.api.13 ports it
with the worklist.
"""

from typing import Any, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub


class CollectionAttentionCase(TypedDict):
  case_id: UUID
  invoice_id: UUID
  reason: str


async def collection_attention_case_ids(session: Any, company_id: UUID) -> list[CollectionAttentionCase]:
  """The cases a person must look at, each with its reason: submission_failed (a refused handover, until a new one
  or the invoice is settled), sync_error (an open case whose last read failed), payment_excess and the bank sweep's
  and reconcile's reasons. Read as the session (members of the company only)."""
  raise PortStub("supabase/migrations/20261012030500_collection_bank_sweep_and_reconcile.sql:collection_attention_case_ids")
