"""Ingest matcher: the debit of a bank payment Fortknox initiated (find_order_for_debit: the order's end-to-end id, or a unique
amount, account and date match; port of src/lib/payments/orders/ingest-matcher.ts, ported early by banking.delta.18).

The owner approved and BankID-signed exactly this payment, so the bank's matching debit is the confirmation: the supplier payment is
booked here, as the user who approved the order, and the payment row settles the order (settle_order_with_debit). When the booking is
refused (a locked period, an invoice no longer open, amounts apart) the row keeps the suggestion a person confirms. Runs before the
supplier heuristics: it is the strongest evidence there is.

The debit of an order without an invoice (skattekonto, salary) only links the order (link_order_to_debit): the row is booked the way it
always is, so the pass answers 'none' and the matchers after it and the mapping rule still run on it. A link from a bank-feed debit
that fails here is made by the status sync's sweep.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.transactions.ingest_matcher import IngestBatch, IngestMatcher, IngestRow, MatchOutcome
from api.transactions.payments.order_auto_settle import PAYMENT_ORDER_MATCH_METHOD, link_order_to_debit, load_open_payment_orders, settle_order_with_debit
from api.transactions.payments.order_debit_match import find_linkable_order_for_debit, find_order_for_debit


def debit_for_order_match(stored: Mapping[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
  """The inserted row as find_order_for_debit reads it. The stored row wins (its description is the display title, the original is kept
  beside it); the raw row fills what a store path did not return."""

  def first(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)

  return {
    **{
      key: first(stored.get(key), raw.get(key))
      for key in ("amount", "currency", "date", "value_date", "reference", "counterparty_iban", "counterparty_account", "end_to_end_id")
    },
    "cash_account_id": stored.get("cash_account_id"),
    "description": first(stored.get("original_description"), stored.get("description"), raw.get("description")),
  }


async def _link_order_without_invoice(batch: IngestBatch, open_: Sequence[Mapping[str, Any]], tx: Mapping[str, Any], debit: Mapping[str, Any]) -> None:
  """Link the order without an invoice this debit pays, if one; never books and never explains the row."""
  link = find_linkable_order_for_debit(debit, open_)
  if link is None:
    return
  # One debit per order per batch.
  batch.claims.add("payment_order", link["order"]["id"])
  linked = await link_order_to_debit(batch.session, {"order": link["order"], "transaction": tx, "basis": link["basis"], "log": batch.log})
  batch.log.info(
    "payment order linked to its debit" if linked["ok"] else "payment order left for the status sync",
    orderId=link["order"]["id"],
    transactionId=tx["id"],
    basis=link["basis"],
    **({} if linked["ok"] else {"reason": linked["reason"]}),
  )


async def _prepare(batch: IngestBatch) -> list[dict[str, Any]]:
  # The company's open orders, read once per batch; never raises.
  return await load_open_payment_orders(batch.session, batch.company_id)


async def _match(batch: IngestBatch, state: Any, row: IngestRow) -> MatchOutcome:
  tx = row.tx
  open_ = [order for order in state if not batch.claims.has("payment_order", order["id"])]
  if not open_:
    return "none"
  debit = debit_for_order_match(tx, row.raw)
  match = find_order_for_debit(debit, open_)
  if match is None:
    await _link_order_without_invoice(batch, open_, tx, debit)
    return "none"
  order = match["order"]
  invoice_id = order["supplier_invoice_id"]
  if not invoice_id or batch.claims.has("supplier_invoice", invoice_id):
    return "none"

  # One debit per order per batch, booked or suggested.
  batch.claims.add("payment_order", order["id"])
  settled = await settle_order_with_debit(
    batch.session, {"order": order, "transaction": tx, "confidence": match["confidence"], "basis": match["basis"], "log": batch.log}
  )
  if not settled["ok"]:
    if row.reread and tx.get("potential_supplier_invoice_id") is not None and str(tx["potential_supplier_invoice_id"]) == str(invoice_id):
      # The row already points at this invoice: nothing new to say.
      batch.claims.add("supplier_invoice", invoice_id)
      return "explained"
    if await batch.update_transaction(tx["id"], {"potential_supplier_invoice_id": invoice_id}) is not None:
      # A hint that did not land leaves the row to the heuristics.
      return "none"
    await batch.log_match(
      tx["id"],
      "auto_suggested",
      {
        "supplierInvoiceId": invoice_id,
        "matchConfidence": match["confidence"],
        "matchMethod": PAYMENT_ORDER_MATCH_METHOD,
        "newState": {
          "payment_order_id": order["id"],
          "matched_by": match["basis"],
          "auto_settle_refused": settled["reason"],
          **({"code": settled["code"]} if settled.get("code") else {}),
        },
      },
    )
  batch.claims.add("supplier_invoice", invoice_id)
  batch.pools.drain_supplier_invoice(invoice_id)
  batch.result["auto_matched_invoices"] += 1
  return "explained"


PAYMENT_ORDER_INGEST_MATCHER = IngestMatcher(
  id="payment-order", order=310, module="payments", direction="expense", on_reread=True, prepare=_prepare, match=_match
)
