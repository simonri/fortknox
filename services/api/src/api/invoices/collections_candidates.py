"""The overdue invoices that can go to collection (src/lib/collections/candidates.ts, invoicing.api.16).

Stub (PLAN 4.10), needed by GET /collections/candidates (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def list_collection_candidates(
  session: AsyncSession, *, company_id: Any, connection: Any, features: Any, include_ineligible: bool
) -> list[dict[str, Any]]:
  """listCollectionCandidates: the company's overdue invoices the handover checks pass, and with include_ineligible the ones
  they stop, each with its `blocks`."""
  raise PortStub("src/lib/collections/candidates.ts:listCollectionCandidates")
