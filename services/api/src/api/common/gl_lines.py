"""Ports of two general-ledger read RPCs whose db_objects rows are platform's (python_service):

- `get_unlinked_gl_lines(p_company_id, p_account_number, p_date_from, p_date_to)` (SECURITY DEFINER; tenant guard of
  migration 20260611120000_gl_lines_rpc_tenant_guard). Its callers are reconciliation's (lib/reconciliation/
  bank-reconciliation.ts, overview-rows.ts) and reports' behandlingshistorik.
- `get_account_period_activity(p_company_id, p_start, p_end, p_accounts, p_exclude_journal_entry_id)` (SECURITY
  INVOKER), called by ledger's app/api/bookkeeping/account-balances route.

Tenancy: Accounted's guard let anon/authenticated callers read only their own companies while the service role and
direct connections bypassed it, and the invoker function got the same split from RLS on journal_entries. In
Fortknox the JWT role is `authenticated` exactly when app.user_id is set (DECISIONS 2026-11-15), so both read
`app.current_user_id() IS NULL OR public.caller_is_company_member(company)`: a signed-in non-member gets no rows,
never an error, and the trusted server path (no user) reads everything, as before.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text


@dataclass(frozen=True, slots=True)
class UnlinkedGlLine:
  line_id: UUID
  journal_entry_id: UUID
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str | None
  entry_date: date
  voucher_number: int
  voucher_series: str
  entry_description: str
  source_type: str | None


_UNLINKED = text("""
  SELECT
    jel.id AS line_id,
    je.id AS journal_entry_id,
    jel.debit_amount,
    jel.credit_amount,
    jel.line_description,
    je.entry_date,
    je.voucher_number,
    je.voucher_series,
    je.description AS entry_description,
    je.source_type
  FROM public.journal_entry_lines jel
  JOIN public.journal_entries je ON je.id = jel.journal_entry_id
  WHERE jel.account_number = :account_number
    AND je.company_id = :company_id
    AND je.status = 'posted'
    AND je.source_type IS DISTINCT FROM 'opening_balance'
    AND je.source_type IS DISTINCT FROM 'storno'
    AND (CAST(:date_from AS date) IS NULL OR je.entry_date >= :date_from)
    AND (CAST(:date_to AS date) IS NULL OR je.entry_date <= :date_to)
    AND NOT EXISTS (
      SELECT 1
      FROM public.transactions t
      WHERE t.journal_entry_id = je.id
        AND t.company_id = :company_id
    )
    AND NOT EXISTS (
      SELECT 1
      FROM public.transaction_voucher_links l
      WHERE l.journal_entry_id = je.id
        AND l.company_id = :company_id
    )
    -- Tenant guard: a signed-in caller may only read its own companies; the trusted server path (no user) bypasses.
    AND (app.current_user_id() IS NULL OR public.caller_is_company_member(je.company_id))
  ORDER BY je.entry_date, je.voucher_number
""")


async def get_unlinked_gl_lines(
  session: AsyncSession,
  company_id: UUID,
  account_number: str = "1930",
  date_from: date | None = None,
  date_to: date | None = None,
) -> list[UnlinkedGlLine]:
  """Posted lines on `account_number` (opening balances and storno excluded) whose verifikat no bank transaction or
  transaction_voucher_link points at, in entry_date then voucher_number order."""
  rows = await session.execute(_UNLINKED, {"company_id": company_id, "account_number": account_number, "date_from": date_from, "date_to": date_to})
  return [UnlinkedGlLine(**row._asdict()) for row in rows]


@dataclass(frozen=True, slots=True)
class AccountPeriodActivity:
  account_number: str
  debit: Decimal
  credit: Decimal


_PERIOD_ACTIVITY = text("""
  SELECT
    l.account_number,
    COALESCE(sum(l.debit_amount), 0)::numeric AS debit,
    COALESCE(sum(l.credit_amount), 0)::numeric AS credit
  FROM public.journal_entries je
  JOIN public.journal_entry_lines l ON l.journal_entry_id = je.id
  WHERE je.company_id = :company_id
    AND je.status IN ('posted', 'reversed')
    AND je.entry_date >= :start
    AND je.entry_date <= :end
    AND l.account_number = ANY (:accounts)
    AND (
      CAST(:exclude AS uuid) IS NULL
      OR je.id <> :exclude
    )
    -- RLS on journal_entries (SECURITY INVOKER) in Accounted.
    AND (app.current_user_id() IS NULL OR public.caller_is_company_member(je.company_id))
  GROUP BY l.account_number
  ORDER BY l.account_number
""").bindparams(bindparam("accounts", type_=ARRAY(Text())))


async def get_account_period_activity(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: Sequence[str],
  exclude_journal_entry_id: UUID | None = None,
) -> list[AccountPeriodActivity]:
  """Debit and credit sums per account over posted and reversed verifikat dated start..end, optionally without one
  entry (the opening balance the caller adds itself), in account order. Accounts with no activity have no row."""
  rows = await session.execute(
    _PERIOD_ACTIVITY,
    {"company_id": company_id, "start": start, "end": end, "accounts": list(accounts), "exclude": exclude_journal_entry_id},
  )
  return [AccountPeriodActivity(**row._asdict()) for row in rows]
