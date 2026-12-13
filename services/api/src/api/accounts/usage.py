"""get_account_usage_counts (db_objects: ledger, python_service): the company's journal-line count per account.

journal_entry_lines has no company_id: the scope comes from the parent entry, so another company's use of the same
BAS number never counts. Every entry status counts (a draft line still references the account): posted and reversed
verifikat from the ledger_account_days summaries once they are built for the company, the rest from the lines.
Accounts never posted to are absent, which is the "unused" signal the kontoplan UI and the prune flow key on.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# ledger_account_days_ready(p_company_id) is EXISTS in ledger_account_days_companies: once the build cron has reached
# the company, posted and reversed verifikat count from the ledger summaries.
_USAGE = text("""
  WITH ready AS (
    SELECT EXISTS (
      SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)
    ) AS indexed
  )
  SELECT u.account_number, sum(u.n)::bigint AS usage_count
  FROM (
    -- Posted and reversed verifikat: the ledger summaries.
    SELECT d.account_number, sum(d.line_count)::bigint AS n
    FROM public.ledger_account_days d
    WHERE d.company_id = CAST(:company_id AS uuid)
      AND (SELECT indexed FROM ready)
    GROUP BY d.account_number

    UNION ALL

    -- The verifikat the summaries leave out (draft, cancelled, and a status of NULL, which the column allows): a
    -- draft line still names the account. The lateral keeps the lines a probe per entry.
    SELECT l.account_number, count(*)::bigint
    FROM public.journal_entries je
    CROSS JOIN LATERAL (
      SELECT jl.account_number
      FROM public.journal_entry_lines jl
      WHERE jl.journal_entry_id = je.id
      OFFSET 0
    ) l
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND (je.status IS NULL OR (je.status <> 'posted' AND je.status <> 'reversed'))
      AND (SELECT indexed FROM ready)
    GROUP BY l.account_number

    UNION ALL

    -- Summaries not built for this company: every line, as before.
    SELECT l.account_number, count(*)::bigint
    FROM public.journal_entry_lines l
    JOIN public.journal_entries je ON je.id = l.journal_entry_id
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND NOT (SELECT indexed FROM ready)
    GROUP BY l.account_number
  ) u
  GROUP BY u.account_number
  HAVING sum(u.n) > 0
""")


async def get_account_usage_counts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Rows `{account_number, usage_count}` as the RPC returned them (unordered, as the SQL function's GROUP BY)."""
  rows = await session.execute(_USAGE, {"company_id": company_id})
  return [{"account_number": row.account_number, "usage_count": int(row.usage_count)} for row in rows]
