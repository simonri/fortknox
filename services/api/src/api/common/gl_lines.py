"""Ports of three general-ledger read RPCs whose db_objects rows are platform's (python_service):

- `get_unlinked_gl_lines(p_company_id, p_account_number, p_date_from, p_date_to)` (SECURITY DEFINER), at the pin
  (20261129103517) the composition of reconciliation's candidate narrowing and predicate (api.reconciliation.candidates),
  which carry its tenant guard. Its callers are reconciliation's (lib/reconciliation/bank-reconciliation.ts,
  overview-rows.ts) and reports' behandlingshistorik.
- `get_account_period_activity(p_company_id, p_start, p_end, p_accounts, p_exclude_journal_entry_id)` (SECURITY
  INVOKER), called by ledger's app/api/bookkeeping/account-balances route.
- `get_entries_with_account_lines(p_company_id, p_start, p_end, p_accounts, p_statuses, p_all_lines)` (SECURITY
  INVOKER, 20261023094040), called by bookkeeping's fetchEntriesWithAccountLines (lib/bookkeeping/entry-lines.ts) for
  the periodisk sammanställning's EU sales and the reverse-charge basis scan's fiktiv moms.

Tenancy: Accounted's guard let anon/authenticated callers read only their own companies while the service role and
direct connections bypassed it, and the invoker functions got the same split from RLS on journal_entries. In
Fortknox the JWT role is `authenticated` exactly when app.user_id is set (DECISIONS 2026-11-15), so all read
`app.current_user_id() IS NULL OR public.caller_is_company_member(company)`: a signed-in non-member gets no rows,
never an error, and the trusted server path (no user) reads everything, as before.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from api.reconciliation.candidates import bank_account_unlinked_entries, bank_account_unlinked_lines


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
  remaining_amount: Decimal | None
  linked_elsewhere: bool


async def get_unlinked_gl_lines(
  session: AsyncSession,
  company_id: UUID,
  account_number: str = "1930",
  date_from: date | None = None,
  date_to: date | None = None,
) -> list[UnlinkedGlLine]:
  """The RPC at 20261129103517: bank_account_unlinked_lines over bank_account_unlinked_entries' verifikat. Posted lines
  on `account_number` whose verifikat no bank row of THIS account settles (opening balances, storno and a correction
  that cancels with its same-day storno excluded), in entry_date then voucher_number order. A verifikat held only by
  rows on its other bank accounts (the second leg of a transfer) is listed with linked_elsewhere."""
  entry_ids = await bank_account_unlinked_entries(session, company_id, account_number, date_from, date_to)
  rows = await bank_account_unlinked_lines(session, company_id, account_number, date_from, date_to, entry_ids)
  return [UnlinkedGlLine(**row) for row in rows]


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


# ledger_account_days_ready(p_company_id) picks the days: those ledger_account_days holds a line on the accounts for,
# once the build cron has reached the company, and every day of the period before that.
_ENTRIES_WITH_ACCOUNT_LINES = text("""
  WITH ready AS (
    SELECT EXISTS (
      SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)
    ) AS indexed
  ),
  days AS (
    SELECT DISTINCT d.entry_date
    FROM public.ledger_account_days d, ready
    WHERE ready.indexed
      AND d.company_id = CAST(:company_id AS uuid)
      AND d.entry_date >= CAST(:start AS date)
      AND d.entry_date <= CAST(:end AS date)
      AND d.account_number = ANY (:accounts)
      AND d.line_count > 0
    UNION ALL
    SELECT g::date
    FROM ready, generate_series(CAST(:start AS date)::timestamp, CAST(:end AS date)::timestamp, interval '1 day') g
    WHERE NOT ready.indexed
  )
  SELECT COALESCE((
    SELECT jsonb_agg(jsonb_build_object(
      'id', e.id,
      'voucher_series', e.voucher_series,
      'voucher_number', e.voucher_number,
      'entry_date', e.entry_date,
      'description', e.description,
      'status', e.status,
      'source_type', e.source_type,
      'source_id', e.source_id,
      'reverses_id', e.reverses_id,
      'correction_of_id', e.correction_of_id,
      'lines', x.lines
    ) ORDER BY e.id)
    FROM public.journal_entries e
    CROSS JOIN LATERAL (
      SELECT jsonb_agg(jsonb_build_object(
        'id', l.id,
        'account_number', l.account_number,
        'debit_amount', l.debit_amount,
        'credit_amount', l.credit_amount
      ) ORDER BY l.account_number, l.sort_order, l.id) AS lines
      FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = e.id
        AND (CAST(:all_lines AS boolean) OR l.account_number = ANY (:accounts))
    ) x
    WHERE e.company_id = CAST(:company_id AS uuid)
      -- The literal list lets the planner use the posted-entries index.
      AND e.status IN ('posted', 'reversed')
      AND e.status = ANY (:statuses)
      AND e.entry_date IN (SELECT entry_date FROM days)
      AND e.entry_date >= CAST(:start AS date)
      AND e.entry_date <= CAST(:end AS date)
      AND EXISTS (
        SELECT 1 FROM public.journal_entry_lines a
        WHERE a.journal_entry_id = e.id
          AND a.account_number = ANY (:accounts)
      )
      -- RLS on journal_entries (SECURITY INVOKER) in Accounted.
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(e.company_id))
  ), '[]'::jsonb)::text
""").bindparams(bindparam("accounts", type_=ARRAY(Text())), bindparam("statuses", type_=ARRAY(Text())))


async def get_entries_with_account_lines(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: Sequence[str],
  statuses: Sequence[str],
  all_lines: bool,
) -> list[dict[str, Any]]:
  """The verifikat of a company dated start..end with one of `statuses` (posted, reversed) that have a line on
  `accounts`, ordered by id, each with its lines on `accounts` (or, with `all_lines`, every line it has) ordered by
  account, sort_order and id: the RPC's jsonb, amounts as Decimal."""
  raw = await session.scalar(
    _ENTRIES_WITH_ACCOUNT_LINES,
    {"company_id": company_id, "start": start, "end": end, "accounts": list(accounts), "statuses": list(statuses), "all_lines": all_lines},
  )
  return json.loads(raw, parse_float=Decimal)
