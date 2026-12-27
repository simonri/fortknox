"""generate_trial_balance over the test's own posted entries, for the closing services that read it (reports has not ported it
yet)."""

from typing import Any
from uuid import UUID

import pytest
from api.reports import service as reports
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def _trial_balance(session: AsyncSession, company_id: UUID, fiscal_period_id: str, *, closing_entry: str = "exclude") -> dict[str, Any]:
  assert closing_entry == "include"
  rows = await session.execute(
    text("""
      SELECT l.account_number, sum(l.debit_amount) AS closing_debit, sum(l.credit_amount) AS closing_credit
        FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
       WHERE e.company_id = :c AND e.fiscal_period_id = CAST(:p AS uuid) AND e.status IN ('posted', 'reversed')
       GROUP BY l.account_number
    """),
    {"c": company_id, "p": fiscal_period_id},
  )
  return {"rows": [dict(row) for row in rows.mappings()]}


def fake_trial_balance(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(reports, "generate_trial_balance", _trial_balance)
