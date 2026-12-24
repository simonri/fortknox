"""The bank legs no bank row or payment explains yet (the get_unexplained_bank_legs RPC of migration 20261023094100,
python_service; called by src/lib/invoices/duplicate-payment-detection.ts, the batch covering-set search).

The RPC had two bodies with one answer: a company whose ledger index is built (ledger_account_entries) finds the
verifikat of one account there, any other in the journal. SECURITY INVOKER, so RLS filtered every table it read: a
signed-in caller who is no member of the company reads none.
"""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation import db
from api.reconciliation.bank_facts import INDEXED_ENTRIES, readable_company

_LINE_ON_ACCOUNT = """
  CASE WHEN CAST(:account_number AS text) IS NOT NULL THEN l.account_number = :account_number
       ELSE l.account_number >= '1910' AND l.account_number <= '1949' END
"""
_SCAFFOLDING = "('storno', 'correction', 'opening_balance')"

_JOURNAL_CANDIDATES = f"""
  SELECT e.id
  FROM public.journal_entries e
  WHERE e.company_id = CAST(:company_id AS uuid)
    AND e.status = 'posted'
    AND e.entry_date >= :low
    AND e.entry_date <= :high
    AND e.source_type NOT IN {_SCAFFOLDING}
    AND EXISTS (SELECT 1 FROM public.journal_entry_lines l WHERE l.journal_entry_id = e.id AND {_LINE_ON_ACCOUNT})
"""
_INDEXED_CANDIDATES = f"SELECT a.id FROM ({INDEXED_ENTRIES}) a WHERE a.entry_date >= :low AND a.entry_date <= :high"


def _legs_sql(candidates: str) -> str:
  return f"""
    WITH pointed AS MATERIALIZED (
      SELECT t.journal_entry_id AS id
      FROM public.transactions t
      WHERE t.company_id = CAST(:company_id AS uuid)
        AND t.journal_entry_id IS NOT NULL
        AND t.id <> ALL (CAST(:own AS uuid[]))
    ),
    candidates AS MATERIALIZED ({candidates}),
    live AS MATERIALIZED (
      SELECT c.id
      FROM candidates c
      JOIN public.journal_entries e ON e.id = c.id
      WHERE NOT EXISTS (SELECT 1 FROM pointed p WHERE p.id = c.id)
        AND e.status = 'posted'
        AND e.source_type NOT IN {_SCAFFOLDING}
    ),
    unexplained AS MATERIALIZED (
      SELECT c.id
      FROM live c
      WHERE NOT EXISTS (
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
    )
    SELECT e.id AS journal_entry_id, e.entry_date, e.description, e.voucher_series, e.voucher_number, e.status,
           e.source_type, l.account_number, l.debit_amount, l.credit_amount
    FROM unexplained c
    JOIN public.journal_entries e ON e.id = c.id
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE {_LINE_ON_ACCOUNT}
    ORDER BY l.id
  """


async def get_unexplained_bank_legs(
  session: AsyncSession, company_id: UUID | str, account_number: str | None, low: date, high: date, own_transaction_ids: Sequence[UUID | str]
) -> list[dict[str, Any]]:
  """The RPC's rows (journal_entry_id, entry_date, description, voucher_series, voucher_number, status, source_type,
  account_number, debit_amount, credit_amount): the lines on the account (None: 1910-1949) of posted verifikat dated
  low..high that are no storno, correction or opening balance and that no bank row other than `own_transaction_ids`, no
  payment with a bank row and no voucher link holds, in line id order."""
  company, indexed = await readable_company(session, company_id)
  candidates = _INDEXED_CANDIDATES if indexed and account_number is not None else _JOURNAL_CANDIDATES
  return await db.rows(
    session,
    _legs_sql(candidates),
    {"company_id": company, "account_number": account_number, "low": low, "high": high, "own": [str(i) for i in own_transaction_ids]},
  )
