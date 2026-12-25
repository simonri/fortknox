"""Stranded bank rows re-linked to their verifikat (issue #2835): port of the `relink_stranded_transactions` RPC
(migrations 20260921230500, 20260922090239 and 20261016180600; db_objects: banking, python_service), ported at the
banking gate.

A bank row left as is_business = true with no verifikat anchor, whose bank event sits on an unlinked posted 19xx line
of the same signed amount and date, is re-linked to that verifikat: transactions.journal_entry_id,
reconciliation_method = 'auto_exact' and the link basis ('rule_amount_date' with its rule id) only, never a journal
entry, with one BankTransactionStrandedRelinked behandlingshistorik event per row. Only a unique pairing is linked, plus balanced n:n groups when
pair_balanced_groups is True; every other stranded row is reported (unsupported_currency, no_counterpart, ambiguous)
and left alone.

The statement is the RPC's single CTE, verbatim: the UPDATE re-asserts the predicate (the kept SQL
is_transaction_booked) in the same statement, so a row booked, released or ignored between the scan and the write is
left as it is, and the `logged` CTE inserts the processing_history rows in that statement. A write first takes the
company's cash-history lock (the kept SQL lock_cash_account_company, 20260922090239). Operator-only (service_role in
Accounted, driven by scripts/migration/relink-released-bank-rows.ts): no API route reaches it. Dry run by default; a
company is always required and a write needs an actor `{type, id}` (22023 otherwise). The caller owns the transaction.
"""

import json
from collections.abc import Mapping
from typing import Any, Literal, TypedDict
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.psd2 import jtext
from api.common.link_basis import door_link_basis
from api.transactions.bank_booking_state import RpcError

type LockState = Literal["open", "locked", "closed", "company_lock_date", "no_period"]
type RelinkOutcome = Literal["unique", "balanced_group", "ambiguous", "no_counterpart", "unsupported_currency"]


class StrandedRelinkRow(TypedDict):
  transaction_id: str
  transaction_date: str
  amount: Any
  currency: str
  ledger_account: str
  lock_state: LockState
  competing_rows: int
  candidate_lines: int
  outcome: RelinkOutcome
  journal_entry_id: str | None
  selected: bool
  relinked: bool


_RELINK_SQL = text("""
  WITH primary_account AS (
    SELECT ca.ledger_account
    FROM public.cash_accounts ca
    WHERE ca.company_id = CAST(:company_id AS uuid) AND ca.is_primary
    LIMIT 1
  ),
  unbooked AS (
    SELECT
      t.id,
      t.date,
      t.amount,
      t.currency,
      t.category,
      t.reconciliation_method,
      (t.is_business IS TRUE) AS is_stranded,
      COALESCE(ca.ledger_account, (SELECT pa.ledger_account FROM primary_account pa), '1930') AS ledger_account,
      (t.currency = 'SEK' AND COALESCE(ca.currency, 'SEK') = 'SEK') AS is_sek
    FROM public.transactions t
    LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id AND ca.company_id = t.company_id
    WHERE t.company_id = CAST(:company_id AS uuid)
      AND t.is_ignored = false
      AND t.journal_entry_id IS NULL
      AND NOT public.is_transaction_booked(t.id)
  ),
  free_lines AS (
    SELECT
      jel.id AS line_id,
      je.id AS entry_id,
      jel.account_number,
      je.entry_date,
      je.voucher_series,
      je.voucher_number,
      round(jel.debit_amount - jel.credit_amount, 2) AS signed_amount
    FROM public.journal_entry_lines jel
    JOIN public.journal_entries je ON je.id = jel.journal_entry_id
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND je.status = 'posted'
      AND je.source_type IS DISTINCT FROM 'opening_balance'
      AND je.source_type IS DISTINCT FROM 'storno'
      AND je.source_type IS DISTINCT FROM 'correction'
      AND jel.account_number LIKE '19%'
      AND round(jel.debit_amount - jel.credit_amount, 2) <> 0
      AND NOT EXISTS (
        SELECT 1 FROM public.transactions lt
        WHERE lt.journal_entry_id = je.id AND lt.company_id = CAST(:company_id AS uuid))
      AND NOT EXISTS (
        SELECT 1 FROM public.transaction_voucher_links l
        WHERE l.journal_entry_id = je.id AND l.company_id = CAST(:company_id AS uuid))
  ),
  ranked_rows AS (
    SELECT u.*,
      count(*) OVER w AS competing_rows,
      bool_and(u.is_stranded) OVER w AS all_stranded,
      row_number() OVER (PARTITION BY u.ledger_account, u.date, round(u.amount, 2) ORDER BY u.id) AS pair_no
    FROM unbooked u
    WINDOW w AS (PARTITION BY u.ledger_account, u.date, round(u.amount, 2))
  ),
  ranked_lines AS (
    SELECT f.*,
      count(*) OVER (PARTITION BY f.account_number, f.entry_date, f.signed_amount) AS candidate_lines,
      row_number() OVER (PARTITION BY f.account_number, f.entry_date, f.signed_amount
        ORDER BY f.voucher_series, f.voucher_number, f.line_id) AS pair_no
    FROM free_lines f
  ),
  line_counts AS (
    SELECT DISTINCT f.account_number, f.entry_date, f.signed_amount, f.candidate_lines
    FROM ranked_lines f
  ),
  judged AS (
    SELECT
      r.id,
      r.date,
      r.amount,
      r.currency,
      r.category,
      r.reconciliation_method,
      r.ledger_account,
      r.competing_rows::integer AS competing_rows,
      COALESCE(lc.candidate_lines, 0)::integer AS candidate_lines,
      CASE
        WHEN NOT r.is_sek THEN 'unsupported_currency'
        WHEN COALESCE(lc.candidate_lines, 0) = 0 THEN 'no_counterpart'
        WHEN r.competing_rows = 1 AND lc.candidate_lines = 1 THEN 'unique'
        WHEN r.competing_rows = lc.candidate_lines AND r.all_stranded THEN 'balanced_group'
        ELSE 'ambiguous'
      END AS outcome,
      r.pair_no
    FROM ranked_rows r
    LEFT JOIN line_counts lc
      ON lc.account_number = r.ledger_account
     AND lc.entry_date = r.date
     AND lc.signed_amount = round(r.amount, 2)
    WHERE r.is_stranded
  ),
  paired AS (
    SELECT j.*,
      CASE WHEN j.outcome IN ('unique', 'balanced_group') THEN rl.entry_id END AS entry_id,
      (j.outcome = 'unique' OR (j.outcome = 'balanced_group' AND CAST(:pair_balanced_groups AS boolean))) AS selected,
      CASE
        WHEN cs.bookkeeping_locked_through IS NOT NULL
             AND j.date <= cs.bookkeeping_locked_through THEN 'company_lock_date'
        WHEN fp.id IS NULL THEN 'no_period'
        WHEN fp.is_closed THEN 'closed'
        WHEN fp.locked_at IS NOT NULL THEN 'locked'
        ELSE 'open'
      END AS lock_state
    FROM judged j
    LEFT JOIN ranked_lines rl
      ON rl.account_number = j.ledger_account
     AND rl.entry_date = j.date
     AND rl.signed_amount = round(j.amount, 2)
     AND rl.pair_no = j.pair_no
    LEFT JOIN public.company_settings cs ON cs.company_id = CAST(:company_id AS uuid)
    LEFT JOIN LATERAL (
      SELECT p.id, p.is_closed, p.locked_at
      FROM public.fiscal_periods p
      WHERE p.company_id = CAST(:company_id AS uuid)
        AND p.period_start <= j.date
        AND p.period_end >= j.date
      ORDER BY p.period_start DESC
      LIMIT 1
    ) fp ON true
  ),
  updated AS (
    UPDATE public.transactions t
    SET journal_entry_id = g.entry_id,
        reconciliation_method = 'auto_exact',
        link_basis = CAST(:link_basis AS text),
        link_evidence = jsonb_build_object('rule_id',
          CASE g.outcome WHEN 'unique' THEN 'auto_exact_unique' ELSE 'auto_exact_balanced_group' END),
        updated_at = now()
    FROM paired g
    WHERE NOT CAST(:dry_run AS boolean)
      AND g.selected
      AND g.entry_id IS NOT NULL
      AND t.id = g.id
      AND t.company_id = CAST(:company_id AS uuid)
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
      CAST(:company_id AS uuid),
      CAST(:correlation_id AS uuid),
      'BankTransaction',
      g.id,
      'BankTransactionStrandedRelinked',
      jsonb_build_object(
        'issue', 2835,
        'rule', CASE g.outcome WHEN 'unique' THEN 'auto_exact_unique' ELSE 'auto_exact_balanced_group' END,
        'lock_state', g.lock_state,
        'previous', jsonb_build_object(
          'journal_entry_id', NULL,
          'reconciliation_method', g.reconciliation_method
        ),
        'after', jsonb_build_object(
          'journal_entry_id', g.entry_id,
          'reconciliation_method', 'auto_exact'
        )
      ),
      CAST(:actor AS jsonb),
      now()
    FROM paired g
    JOIN updated u ON u.id = g.id
    RETURNING aggregate_id
  )
  SELECT
    g.id::text AS transaction_id,
    g.date::text AS transaction_date,
    g.amount,
    g.currency,
    g.ledger_account,
    g.lock_state,
    g.competing_rows,
    g.candidate_lines,
    g.outcome,
    g.entry_id::text AS journal_entry_id,
    g.selected,
    (u.id IS NOT NULL) AS relinked
  FROM paired g
  LEFT JOIN updated u ON u.id = g.id
  ORDER BY g.date, g.id
""")


async def relink_stranded_transactions(
  session: AsyncSession,
  company_id: UUID | str | None,
  dry_run: bool = True,
  pair_balanced_groups: bool = False,
  actor: Mapping[str, Any] | None = None,
  correlation_id: UUID | str | None = None,
) -> list[StrandedRelinkRow]:
  """relink_stranded_transactions(p_company_id, p_dry_run, p_pair_balanced_groups, p_actor, p_correlation_id): one row
  per stranded bank row of the company (date, id order) with its outcome, the verifikat it pairs with, its lock state,
  whether it was selected and whether this call re-linked it. One correlation id (given, else a fresh one) covers the
  call's events."""
  if company_id is None:
    raise RpcError("relink_stranded_transactions: p_company_id is required, this never runs across companies", "22023")
  if not dry_run and (not isinstance(actor, Mapping) or not jtext(actor.get("type")) or not jtext(actor.get("id"))):
    raise RpcError("relink_stranded_transactions: p_actor {type, id} is required for a write", "22023")
  if not dry_run:
    await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": str(company_id)})
  result = await session.execute(
    _RELINK_SQL,
    {
      "company_id": str(company_id),
      "dry_run": dry_run,
      "pair_balanced_groups": pair_balanced_groups,
      "actor": json.dumps(dict(actor)) if isinstance(actor, Mapping) else None,
      # resolve_link_basis: a rule door is the same whoever runs it.
      "link_basis": door_link_basis("rule_amount_date", None),
      "correlation_id": str(correlation_id) if correlation_id is not None else str(uuid4()),
    },
  )
  return [StrandedRelinkRow(**row) for row in result.mappings().all()]  # type: ignore[typeddict-item]
