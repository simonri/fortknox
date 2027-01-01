"""The context the documents operations take (src/lib/operations/types.ts OperationContext)."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger


@dataclass(frozen=True, slots=True)
class OperationContext:
  """lib/operations/types.ts OperationContext: `{ supabase, companyId, userId, log }`."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID
  log: Logger
