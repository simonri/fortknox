"""What the daily batches share (src/lib/pending-operations/daily-batch-staging.ts, agent.api.24).

Stubs (PLAN 4.10), needed by the collections batch (invoicing.api.16). Each batch is ONE staged pending operation per company and
day that a person reviews in Att göra."""

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_FILE = "src/lib/pending-operations/daily-batch-staging.ts"


async def expire_stale_daily_batches(session: AsyncSession, operation_type: str, company_id: Any | None, now: datetime) -> int:
  """expireStaleDailyBatches: reject the pending batches of one type that have waited 72 hours less an hour's run slack (status
  'rejected', rejection_category 'expired', result_data {auto_rejected: true, reason: 'expired'}, resolved_at now): one
  company's, or every company's (None, a cron's sweep). How many were rejected."""
  raise PortStub(f"{_FILE}:expireStaleDailyBatches")


async def resolve_daily_batch_owner(session: AsyncSession, company_id: Any, preferred_user_id: str | None) -> str | None:
  """resolveDailyBatchOwner: who a batch is staged under: the preferred member while still a member, else the company's owner."""
  raise PortStub(f"{_FILE}:resolveDailyBatchOwner")
