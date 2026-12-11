"""Port of the `account_ib_floor(p_company_id, p_account_number, p_through)` RPC (SQL, STABLE, SECURITY INVOKER), whose
db_objects row is platform's (python_service). Its callers are bookkeeping's lib/bookkeeping/ledger-balance.ts and
accruals/manual.ts; reconciliation's candidate narrowing (api.reconciliation.candidates) spells the same rule inline.

The latest ingående balans on an account through a date: posted, labelled opening_balance, on a fiscal year's first
day, skipping a date whose two or more IB verifikat cancel on the account. Everything before it is history the IB
restates. No row: the balance runs over all history.

Tenancy: RLS on journal_entries filtered the invoker function in Accounted; here, as in api.common.gl_lines, a
signed-in caller reads only companies they are a member of and the trusted server path (no user) reads everything.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class AccountIbFloor:
  floor_date: date
  amount: Decimal
  entry_ids: list[UUID]


_ACCOUNT_IB_FLOOR = text("""
  SELECT g.entry_date AS floor_date, g.amount, g.entry_ids
  FROM (
    SELECT e.entry_date,
           round(sum(coalesce(l.debit_amount, 0) - coalesce(l.credit_amount, 0)), 2) AS amount,
           array_agg(DISTINCT e.id) AS entry_ids
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l
      ON l.journal_entry_id = e.id
     AND l.account_number = :account_number
    WHERE e.company_id = :company_id
      AND e.source_type = 'opening_balance'
      AND e.status = 'posted'
      AND (CAST(:through AS date) IS NULL OR e.entry_date <= CAST(:through AS date))
      AND EXISTS (
        SELECT 1 FROM public.fiscal_periods fp
        WHERE fp.company_id = :company_id
          AND fp.period_start = e.entry_date
      )
      -- RLS on journal_entries (SECURITY INVOKER) in Accounted.
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(e.company_id))
    GROUP BY e.entry_date
  ) g
  WHERE NOT (cardinality(g.entry_ids) >= 2 AND g.amount = 0)
  ORDER BY g.entry_date DESC
  LIMIT 1
""")


async def account_ib_floor(
  session: AsyncSession, company_id: UUID, account_number: str, through: date | None = None
) -> AccountIbFloor | None:
  """The RPC's one row, or None when the account has no ingående balans through `through` (None: any date)."""
  row = (
    await session.execute(_ACCOUNT_IB_FLOOR, {"company_id": company_id, "account_number": account_number, "through": through})
  ).one_or_none()
  if row is None:
    return None
  return AccountIbFloor(floor_date=row.floor_date, amount=row.amount, entry_ids=list(row.entry_ids))
