"""get_account_usage_counts (db_objects: ledger, python_service): the company's journal-line count per account.

journal_entry_lines has no company_id: the scope comes from the parent entry, so another company's use of the same
BAS number never counts. Every entry status counts (a draft line still references the account). Accounts never
posted to are absent, which is the "unused" signal the kontoplan UI and the prune flow key on.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_USAGE = text("""
  SELECT l.account_number, count(*)::bigint AS usage_count
  FROM public.journal_entry_lines l
  JOIN public.journal_entries je ON je.id = l.journal_entry_id
  WHERE je.company_id = :company_id
  GROUP BY l.account_number
""")


async def get_account_usage_counts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Rows `{account_number, usage_count}` as the RPC returned them (unordered, as the SQL function's GROUP BY)."""
  rows = await session.execute(_USAGE, {"company_id": company_id})
  return [{"account_number": row.account_number, "usage_count": int(row.usage_count)} for row in rows]
