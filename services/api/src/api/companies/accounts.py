"""list_company_accounts (db_objects python_service): a company's chart of accounts as the RPC's JSON.

Ledger's GET /bookkeeping/accounts (ledger.api.01) called the RPC; it returns the rows exactly as the RPC did
(`to_json` of each chart_of_accounts row, ordered by account number), so the JSON stays Postgres'.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def list_company_accounts(session: AsyncSession, company_id: UUID, active_only: bool = True, account_class: int | None = None) -> list[dict[str, Any]]:
  rows = (
    await session.execute(
      text("""
        SELECT coalesce(json_agg(to_json(c) ORDER BY c.account_number), '[]'::json)
        FROM chart_of_accounts c
        WHERE c.company_id = :c
          AND (NOT :active OR c.is_active)
          AND (CAST(:cls AS integer) IS NULL OR c.account_class = CAST(:cls AS integer))
      """),
      {"c": company_id, "active": active_only, "cls": account_class},
    )
  ).scalar_one()
  return list(rows)
