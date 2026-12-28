"""The AR sub-ledger rule from accounted#2019, checked (port of src/lib/invoices/payment-row-invariant.ts and of its RPC
check_invoice_payment_row_invariant): every settlement writes its invoice_payments row through
record_invoice_payment_row, because the kontantmetod bokslut cut-off reads that table only and books a paid invoice
without a row as a fordran with vilande moms, counting revenue and VAT twice. The rule lives in application code, so a
writer that bypasses it (the sandbox seeder did) breaks it silently; this check makes that visible. Sandbox companies are
left out: their books are demo data."""

from typing import TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PAYMENT_VOUCHER_SOURCE_TYPES = ("invoice_paid", "invoice_cash_payment")
"""Source types of the vouchers that settle a customer invoice: what settle_invoice_payment books for a "Markera som
betald" or a Stripe settlement."""


class InvoicePaymentRowInvariant(TypedDict):
  # Paid customer invoices with a posted payment voucher and no invoice_payments row.
  missing_payment_rows: int
  companies: int
  # At most 20 invoice ids, for the operator; no customer data.
  sample_invoice_ids: list[str]


_CHECK = text("""
  WITH missing AS (
    SELECT DISTINCT i.id, i.company_id
    FROM public.journal_entries je
    JOIN public.invoices i ON i.id = je.source_id AND i.company_id = je.company_id
    LEFT JOIN public.company_settings cs ON cs.company_id = i.company_id
    WHERE je.source_type = ANY(CAST(:source_types AS text[]))
      AND je.status = 'posted'
      AND i.status IN ('paid', 'partially_paid')
      AND coalesce(i.document_type, 'invoice') = 'invoice'
      AND i.paid_amount > 0
      AND NOT coalesce(cs.is_sandbox, false)
      AND NOT EXISTS (SELECT 1 FROM public.invoice_payments p WHERE p.invoice_id = i.id)
  )
  SELECT (SELECT count(*) FROM missing) AS missing_payment_rows,
         (SELECT count(DISTINCT company_id) FROM missing) AS companies,
         ARRAY(SELECT id::text FROM missing ORDER BY missing.id LIMIT 20) AS sample_invoice_ids
""")


async def check_invoice_payment_row_invariant(session: AsyncSession) -> InvoicePaymentRowInvariant:
  """Over every company, as the service role read it: only the weekly invariants cron may call it. Within the RPC's own
  30 s statement timeout."""
  async with session.begin_nested():
    previous = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
    await session.execute(text("SELECT set_config('statement_timeout', '30s', true)"))
    row = (await session.execute(_CHECK, {"source_types": list(PAYMENT_VOUCHER_SOURCE_TYPES)})).mappings().one()
    await session.execute(text("SELECT set_config('statement_timeout', :previous, true)"), {"previous": previous})
  return {
    "missing_payment_rows": row["missing_payment_rows"],
    "companies": row["companies"],
    "sample_invoice_ids": list(row["sample_invoice_ids"]),
  }
