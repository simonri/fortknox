"""Ingest matcher: the open customer invoice an income row pays, as a hint on the row, potential_invoice_id (port of
src/lib/invoices/customer-invoice-ingest-matcher.ts, ported ahead by banking.delta.18). One invoice per batch: a claimed invoice is
never offered to a second row.

A company that switched on auto_book_customer_payments gets the row booked instead when its reference field names that invoice
exactly (api.invoices.customer_payment_auto_book), as a match nobody confirmed. A refused booking leaves the hint. Otherwise this
pass never books: the match route does when a person confirms.
"""

from typing import Any

from api.common.js_error import error_message
from api.common.port_stub import PortStub
from api.invoices.customer_payment_auto_book import auto_book_customer_payment, invoice_named_exactly, read_customer_payment_auto_book
from api.invoices.invoice_matching import CONFIDENCE, best_invoice_match
from api.transactions.ingest_matcher import IngestBatch, IngestMatcher, IngestRow, MatchOutcome


class _AutoBookSwitch:
  """The company's switch, read on the batch's first row whose reference names its invoice exactly, then kept. An unreadable
  switch is off."""

  def __init__(self, batch: IngestBatch) -> None:
    self._batch = batch
    self._on: bool | None = None

  async def is_on(self) -> bool:
    if self._on is None:
      try:
        self._on = await read_customer_payment_auto_book(self._batch.session, self._batch.company_id)
      except PortStub:
        raise
      except Exception as err:
        self._batch.log.warning("auto-book switch unreadable; payments stay suggestions", error=error_message(err))
        self._on = False
    return self._on


async def _prepare(batch: IngestBatch) -> _AutoBookSwitch:
  # Reads nothing yet: most batches have no row the switch could book.
  return _AutoBookSwitch(batch)


async def _match(batch: IngestBatch, state: Any, row: IngestRow) -> MatchOutcome:
  tx, raw = row.tx, row.raw
  pool = await batch.pools.customer_invoices()
  best = best_invoice_match(tx, pool, 0.50)
  if best is None or batch.claims.has("customer_invoice", best["invoice"]["id"]):
    return "none"
  invoice_id, confidence = best["invoice"]["id"], best["confidence"]

  # The payer named the invoice by its OCR number: booked, where the company asked for it and the booking takes it.
  if state is not None and confidence >= CONFIDENCE.OCR_REFERENCE_MATCH:
    reference = tx["reference"] if tx.get("reference") is not None else raw.get("reference")
    currency = tx["currency"] if tx.get("currency") is not None else raw.get("currency")
    exact = invoice_named_exactly(reference, currency, pool["invoices"])
    if exact is not None and str(exact["id"]) == str(invoice_id) and await state.is_on():
      booked = await auto_book_customer_payment(batch.session, batch.company_id, batch.user_id, batch.log, tx, exact)
      if booked["ok"]:
        batch.claims.add("customer_invoice", invoice_id)
        batch.result["auto_matched_invoices"] += 1
        batch.result["auto_booked_payments"] = batch.result.get("auto_booked_payments", 0) + 1
        batch.log.info(
          "customer payment booked by its OCR reference",
          transactionId=tx["id"],
          invoiceId=invoice_id,
          journalEntryId=booked["journalEntryId"],
          invoiceStatus=booked["invoiceStatus"],
        )
        return "explained"
      # Refused: the row gets the hint below, as without the switch.
      batch.log.info("customer payment left as a suggestion", transactionId=tx["id"], invoiceId=invoice_id, code=booked["code"])

  existing_hint = tx.get("potential_invoice_id")
  if row.reread and existing_hint and (str(existing_hint) == str(invoice_id) or confidence < CONFIDENCE.OCR_REFERENCE_MATCH):
    # The hint stands: the re-read brought nothing stronger.
    return "explained"
  await batch.update_transaction(tx["id"], {"potential_invoice_id": invoice_id})
  await batch.log_match(tx["id"], "auto_suggested", {"invoiceId": invoice_id, "matchConfidence": confidence, "matchMethod": best["matchReason"]})
  batch.claims.add("customer_invoice", invoice_id)
  batch.result["auto_matched_invoices"] += 1
  # Explained, so the mapping engine is skipped: an auto-categorised verifikat would conflict with the invoice payment entry.
  return "explained"


CUSTOMER_INVOICE_INGEST_MATCHER = IngestMatcher(
  id="customer-invoice", order=300, module="invoicing", direction="income", on_reread=True, prepare=_prepare, match=_match
)
