"""get_account_budget_line_counts (migration 20261031121200, python_service): the company's budget-line count per
account, which the kontoplan's delete paths read apart from get_account_usage_counts. An account a budget uses is
not deleted as unused (accounted#134).
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_COUNTS = text("""
  SELECT b.account_number, count(*)::bigint AS budget_line_count
  FROM public.budget_lines b
  WHERE b.company_id = :company_id
  GROUP BY b.account_number
""")


async def get_account_budget_line_counts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Rows `{account_number, budget_line_count}`, one per account a budget line of the company uses (unordered, as
  the SQL function's GROUP BY)."""
  rows = await session.execute(_COUNTS, {"company_id": company_id})
  return [{"account_number": row.account_number, "budget_line_count": int(row.budget_line_count)} for row in rows]
