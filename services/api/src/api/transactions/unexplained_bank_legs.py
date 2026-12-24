"""The bank legs no bank row or payment explains yet (port of the get_unexplained_bank_legs RPC of migration
20261023094100; called by src/lib/invoices/duplicate-payment-detection.ts, the batch covering-set search)."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_ON_ACCOUNT = """CASE WHEN CAST(:account AS text) IS NOT NULL THEN l.account_number = CAST(:account AS text)
             ELSE l.account_number >= '1910' AND l.account_number <= '1949' END"""

_ENTRIES = text(f"""
  WITH path AS MATERIALIZED (
    -- allowed: the membership RLS the function's reads had. indexed: ledger_account_days_ready(p_company_id).
    SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)) AS allowed,
           CAST(:account AS text) IS NOT NULL AND EXISTS (
             SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)
           ) AS indexed
  ),
  -- Bank rows other than the searched ones that point at a verifikat: one scan, the common reason a verifikat is
  -- explained, before the per-verifikat checks of the payment tables run on what is left.
  pointed AS MATERIALIZED (
    SELECT t.journal_entry_id AS id
    FROM public.transactions t
    WHERE t.company_id = CAST(:company_id AS uuid)
      AND t.journal_entry_id IS NOT NULL
      AND t.id <> ALL (CAST(:own AS uuid[]))
  ),
  -- Posted and reversed verifikat with a line on the account; their status and source are read below, for the few no
  -- bank row points at.
  candidates AS MATERIALIZED (
    SELECT a.journal_entry_id AS id
    FROM public.ledger_account_entries a
    WHERE (SELECT indexed FROM path)
      AND a.company_id = CAST(:company_id AS uuid)
      AND a.fiscal_period_id IN (SELECT fp.id FROM public.fiscal_periods fp WHERE fp.company_id = CAST(:company_id AS uuid))
      AND a.account_number = CAST(:account AS text)
      AND a.entry_date >= :low
      AND a.entry_date <= :high
    UNION ALL
    SELECT e.id
    FROM public.journal_entries e
    WHERE NOT (SELECT indexed FROM path)
      AND e.company_id = CAST(:company_id AS uuid)
      AND e.status = 'posted'
      AND e.entry_date >= :low
      AND e.entry_date <= :high
      AND e.source_type NOT IN ('storno', 'correction', 'opening_balance')
      AND EXISTS (SELECT 1 FROM public.journal_entry_lines l WHERE l.journal_entry_id = e.id AND {_ON_ACCOUNT})
  ),
  unpointed AS MATERIALIZED (
    SELECT c.id FROM candidates c WHERE NOT EXISTS (SELECT 1 FROM pointed p WHERE p.id = c.id)
  ),
  -- Ordinary posted verifikat only: no storno, rättelse or IB.
  live AS MATERIALIZED (
    SELECT u.id
    FROM unpointed u
    JOIN public.journal_entries e ON e.id = u.id
    WHERE e.status = 'posted' AND e.source_type NOT IN ('storno', 'correction', 'opening_balance')
  )
  SELECT coalesce(array_agg(c.id), '{{}}'::uuid[])
  FROM live c
  WHERE (SELECT allowed FROM path)
    AND NOT EXISTS (
      SELECT 1 FROM public.invoice_payments ip
      WHERE ip.company_id = CAST(:company_id AS uuid) AND ip.journal_entry_id = c.id AND ip.transaction_id IS NOT NULL
    )
    AND NOT EXISTS (
      SELECT 1 FROM public.supplier_invoice_payments sp
      WHERE sp.company_id = CAST(:company_id AS uuid) AND sp.journal_entry_id = c.id AND sp.transaction_id IS NOT NULL
    )
    AND NOT EXISTS (
      SELECT 1 FROM public.transaction_voucher_links k
      WHERE k.company_id = CAST(:company_id AS uuid) AND k.journal_entry_id = c.id
    )
""")

# Ordered by line id, as the detector read its legs, so a verifikat with equal legs on two accounts keeps the same one.
_LEGS = text(f"""
  SELECT e.id AS journal_entry_id, e.entry_date, e.description, e.voucher_series, e.voucher_number, e.status, e.source_type,
         l.account_number, l.debit_amount, l.credit_amount
  FROM unnest(CAST(:ids AS uuid[])) AS c(id)
  JOIN public.journal_entries e ON e.id = c.id
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE {_ON_ACCOUNT}
  ORDER BY l.id
""")


async def get_unexplained_bank_legs(
  session: AsyncSession, company_id: UUID | str, account_number: str | None, low: date, high: date, own_transaction_ids: Sequence[UUID | str]
) -> list[dict[str, Any]]:
  """The RPC's rows: the lines on the account (None: 1910-1949) of posted verifikat dated low..high that are no storno,
  correction or opening balance and that no bank row other than `own_transaction_ids`, no payment with a bank row and no
  voucher link holds. A caller who is no member of the company reads none."""
  params = {"company_id": str(company_id), "account": account_number, "low": low, "high": high, "own": [str(i) for i in own_transaction_ids]}
  ids = (await session.execute(_ENTRIES, params)).scalar_one()
  if not ids:
    return []
  rows = await session.execute(_LEGS, {"ids": [str(i) for i in ids], "account": account_number})
  return [dict(row) for row in rows.mappings()]
