"""Merging customer cards (src/lib/customers/merge-customers.ts and the merge_customers / customer_merge_preview RPCs,
parties.api.04).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/org-number-key): parties.api.04 ports the module.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def customer_merge_preview(
  session: AsyncSession, company_id: UUID, survivor_id: UUID, merged_ids: list[UUID], user_id: UUID | None = None
) -> dict[str, Any]:
  """The `customer_merge_preview(p_company_id, p_survivor_id, p_merged_ids, p_user_id)` RPC (db_objects: parties,
  python_service): merge_customers' dry run, `{ok, code?, details?}` with its refusals (caller, ids, archived
  survivor, different org or VAT numbers, CUSTOMER_MERGE_IDENTITY_CONFLICT) and what would move per merged card."""
  raise PortStub("function:customer_merge_preview")
