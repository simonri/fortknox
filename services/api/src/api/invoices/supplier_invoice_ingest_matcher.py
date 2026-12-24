"""Ingest matcher: the supplier invoice heuristics (find_supplier_invoice_match) for an expense row (port of
src/lib/invoices/supplier-invoice-ingest-matcher.ts, ported ahead by banking.delta.18).

ALWAYS a suggestion (potential_supplier_invoice_id), never a hard link: supplier_invoice_id is reserved for completed matches,
where the match route books the payment voucher when it sets it.
"""

from typing import Any

from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.transactions.ingest_matcher import IngestBatch, IngestMatcher, IngestRow, MatchOutcome


async def _match(batch: IngestBatch, _state: Any, row: IngestRow) -> MatchOutcome:
  tx = row.tx
  if not batch.pools.supplier_invoices:
    return "none"
  match = find_supplier_invoice_match(tx, batch.pools.supplier_invoices)
  if not match or batch.claims.has("supplier_invoice", match["supplierInvoice"]["id"]):
    return "none"

  invoice_id = match["supplierInvoice"]["id"]
  strong = match["confidence"] >= 0.85 and not match.get("ambiguous")
  existing_hint = tx.get("potential_supplier_invoice_id")
  if row.reread and existing_hint and (str(existing_hint) == str(invoice_id) or not strong):
    # The hint stands. A strong match for the invoice it names still drains the pool, as a new row's would.
    if not strong:
      return "none"
    batch.pools.drain_supplier_invoice(invoice_id)
    batch.claims.add("supplier_invoice", invoice_id)
    return "explained"
  await batch.update_transaction(tx["id"], {"potential_supplier_invoice_id": invoice_id})
  await batch.log_match(
    tx["id"], "auto_suggested", {"supplierInvoiceId": invoice_id, "matchConfidence": match["confidence"], "matchMethod": match["matchMethod"]}
  )
  if strong:
    # Drained, so the next row can't claim the same invoice; the mapping engine is skipped, since an auto-categorised verifikat
    # would conflict with the eventual payment booking.
    batch.pools.drain_supplier_invoice(invoice_id)
    batch.claims.add("supplier_invoice", invoice_id)
    batch.result["auto_matched_invoices"] += 1
    return "explained"
  # Lower confidence (0.70-0.85) or ambiguous: tentative, the pool is not drained and the later passes still run.
  return "hinted"


SUPPLIER_INVOICE_INGEST_MATCHER = IngestMatcher(id="supplier-invoice", order=320, module="supplier-invoices", direction="expense", on_reread=True, match=_match)
