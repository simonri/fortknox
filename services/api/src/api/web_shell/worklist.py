"""The nav badge counts (the reads of Accounted's src/lib/hooks/use-worklist-badges.ts, web_shell.web.03).

Accounted's hook ran three head-count selects from the browser through Supabase, scoped by RLS to the caller's
companies and filtered by the company id the hook was given. The SPA has no database client, so GET
/dashboard/worklist-badges runs the same three counts here. The predicates mirror lib/worklist/categories.ts
(countUnbookedTransactions, countUnbookedSkattekontoRows, countPendingOperations), so the badge shows the same number
as every other "att göra" surface.

RLS answered a company the caller is not a member of with zero rows, so a non-member company counts 0. A failing
count is 0, as the hook read `count ?? 0` and treated an errored select as 0.
"""

from typing import TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.companies.permissions import is_company_member

log = create_logger("worklist-badges")

# Unbooked bank transactions: not yet classified business/private, not ignored.
UNBOOKED_TRANSACTIONS_SQL = """
  SELECT count(*) FROM transactions
  WHERE company_id = :c AND is_business IS NULL AND is_ignored = false
"""

# Skattekonto rows waiting for a booking: status 'booked' (Skatteverket booked them) with no journal entry yet.
UNBOOKED_SKATTEKONTO_SQL = """
  SELECT count(*) FROM skattekonto_transactions
  WHERE company_id = :c AND status = 'booked' AND journal_entry_id IS NULL AND is_ignored = false
"""

# Agent-staged operations awaiting review.
PENDING_OPERATIONS_SQL = """
  SELECT count(*) FROM pending_operations
  WHERE company_id = :c AND status = 'pending'
"""


class WorklistBadges(TypedDict):
  uncategorized: int
  pendingOperations: int


async def _count(session: AsyncSession, sql: str, company_id: UUID, what: str) -> int:
  """One head count, or 0 when the select fails (Accounted's `x.error ? 0 : (x.count ?? 0)`). A savepoint keeps a
  failed count from aborting the transaction the other counts run in."""
  try:
    async with session.begin_nested():
      value = (await session.execute(text(sql), {"c": company_id})).scalar()
  except SQLAlchemyError as exc:
    log.warn("worklist badge count failed", {"count": what, "error": str(exc)})
    return 0
  return int(value or 0)


async def get_worklist_badges(session: AsyncSession, user_id: UUID, company_id: UUID) -> WorklistBadges:
  if not await is_company_member(session, company_id, user_id):
    return {"uncategorized": 0, "pendingOperations": 0}
  tx = await _count(session, UNBOOKED_TRANSACTIONS_SQL, company_id, "transactions")
  skv = await _count(session, UNBOOKED_SKATTEKONTO_SQL, company_id, "skattekonto_transactions")
  ops = await _count(session, PENDING_OPERATIONS_SQL, company_id, "pending_operations")
  return {"uncategorized": tx + skv, "pendingOperations": ops}
