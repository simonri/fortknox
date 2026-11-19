"""Stranded categorized bank rows (issue #2057): port of the `repair_stranded_transactions` RPC (migration
20260906170107; db_objects: banking, python_service), driven by `api.cli banking repair-stranded-categorized-transactions`
(banking.script.01).

A row marked as business before #1990 (categorize fails closed) but never booked sits as is_business = true,
journal_entry_id NULL, is_ignored = false with no anchor in any of the three booking locations; the worklist predicate
(is_business IS NULL) hides it. The repair resets the triple the engine's storno path resets (is_business, category,
reconciliation_method -> NULL) so the row returns to "Att bokfora", never touches a journal entry, and writes one
BankTransactionStrandedRepaired behandlingshistorik event per row.

The statement is the RPC's single CTE, verbatim: the UPDATE re-asserts the full predicate (the kept SQL
is_transaction_booked) in the same statement, so a row booked between the scan and the write keeps its booking, and the
`logged` CTE inserts the processing_history rows in that same statement (Postgres runs a data-modifying CTE whether or
not the final SELECT reads it). Operator-only: no API route reaches it. Dry run by default; a write requires one company
and an actor. The caller owns the transaction (the command commits right after a write).
"""

import json
from collections.abc import Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.psd2 import jtext
from api.transactions.bank_booking_state import RpcError

type LockState = Literal["open", "locked", "closed", "company_lock_date", "no_period"]


class StrandedRepairRow(TypedDict):
  transaction_id: str
  company_id: str
  is_sandbox: bool
  transaction_date: str
  amount: Any
  currency: str
  previous_category: str | None
  lock_state: LockState
  repaired: bool


_REPAIR_SQL = text("""
  WITH candidates AS (
    SELECT
      t.id,
      t.company_id,
      COALESCE(cs.is_sandbox, false) AS is_sandbox,
      t.date,
      t.amount,
      t.currency,
      t.category,
      t.reconciliation_method,
      CASE
        WHEN cs.bookkeeping_locked_through IS NOT NULL
             AND t.date <= cs.bookkeeping_locked_through THEN 'company_lock_date'
        WHEN fp.id IS NULL THEN 'no_period'
        WHEN fp.is_closed THEN 'closed'
        WHEN fp.locked_at IS NOT NULL THEN 'locked'
        ELSE 'open'
      END AS lock_state
    FROM public.transactions t
    LEFT JOIN public.company_settings cs ON cs.company_id = t.company_id
    LEFT JOIN LATERAL (
      SELECT p.id, p.is_closed, p.locked_at
      FROM public.fiscal_periods p
      WHERE p.company_id = t.company_id
        AND p.period_start <= t.date
        AND p.period_end >= t.date
      ORDER BY p.period_start DESC
      LIMIT 1
    ) fp ON true
    WHERE (CAST(:company_id AS uuid) IS NULL OR t.company_id = CAST(:company_id AS uuid))
      AND t.is_business = true
      AND t.is_ignored = false
      AND t.journal_entry_id IS NULL
      AND NOT public.is_transaction_booked(t.id)
  ),
  targets AS (
    SELECT c.*
    FROM candidates c
    WHERE NOT CAST(:dry_run AS boolean)
      AND (NOT CAST(:skip_locked AS boolean) OR c.lock_state = 'open')
  ),
  updated AS (
    UPDATE public.transactions t
    SET is_business = NULL,
        category = NULL,
        reconciliation_method = NULL,
        updated_at = now()
    FROM targets g
    WHERE t.id = g.id
      -- Re-asserted inside the write: a row booked between the scan and the
      -- update keeps its booking.
      AND t.is_business = true
      AND t.is_ignored = false
      AND t.journal_entry_id IS NULL
      AND NOT public.is_transaction_booked(t.id)
    RETURNING t.id
  ),
  logged AS (
    INSERT INTO public.processing_history
      (company_id, correlation_id, aggregate_type, aggregate_id, event_type,
       payload, actor, occurred_at)
    SELECT
      g.company_id,
      CAST(:correlation_id AS uuid),
      'BankTransaction',
      g.id,
      'BankTransactionStrandedRepaired',
      jsonb_build_object(
        'issue', 2057,
        'lock_state', g.lock_state,
        'previous', jsonb_build_object(
          'is_business', true,
          'category', g.category,
          'reconciliation_method', g.reconciliation_method
        ),
        'after', jsonb_build_object(
          'is_business', NULL,
          'category', NULL,
          'reconciliation_method', NULL
        )
      ),
      CAST(:actor AS jsonb),
      now()
    FROM targets g
    JOIN updated u ON u.id = g.id
    RETURNING aggregate_id
  )
  SELECT
    c.id::text AS transaction_id,
    c.company_id::text AS company_id,
    c.is_sandbox,
    c.date::text AS transaction_date,
    c.amount,
    c.currency,
    c.category AS previous_category,
    c.lock_state,
    (u.id IS NOT NULL) AS repaired
  FROM candidates c
  LEFT JOIN updated u ON u.id = c.id
  ORDER BY c.company_id, c.date, c.id
""")


async def repair_stranded_transactions(
  session: AsyncSession,
  company_id: UUID | str | None = None,
  dry_run: bool = True,
  skip_locked: bool = True,
  actor: Mapping[str, Any] | None = None,
  correlation_id: UUID | str | None = None,
) -> list[StrandedRepairRow]:
  """repair_stranded_transactions(p_company_id, p_dry_run, p_skip_locked, p_actor, p_correlation_id): one row per
  stranded bank row (company, date, id order) with its lock state and whether this call reset it. A dry run (the
  default) writes nothing; a write needs a company and an actor `{type, id}` (22023 otherwise). Rows in a locked or
  closed period, behind the company lock date or in no period are listed but left alone unless skip_locked is False.
  One correlation id (given, else a fresh one) covers the call's events."""
  if not dry_run:
    if company_id is None:
      raise RpcError("repair_stranded_transactions: p_company_id is required for a write", "22023")
    if not isinstance(actor, Mapping) or not jtext(actor.get("type")) or not jtext(actor.get("id")):
      raise RpcError("repair_stranded_transactions: p_actor {type, id} is required for a write", "22023")
  result = await session.execute(
    _REPAIR_SQL,
    {
      "company_id": str(company_id) if company_id is not None else None,
      "dry_run": dry_run,
      "skip_locked": skip_locked,
      "actor": json.dumps(dict(actor)) if isinstance(actor, Mapping) else None,
      # v_correlation_id: one id for the whole call (a per-row gen_random_uuid() in the SELECT would differ per row).
      "correlation_id": str(correlation_id) if correlation_id is not None else str(uuid4()),
    },
  )
  return [StrandedRepairRow(**row) for row in result.mappings().all()]  # type: ignore[typeddict-item]
