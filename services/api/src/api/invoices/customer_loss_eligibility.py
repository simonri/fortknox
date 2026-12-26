"""Whether an invoice's open claim can take a kundförlust decision, and where the menu shows (port of
src/lib/customer-loss/eligibility.ts; build spec 3.10)."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.invoices.customer_loss_amounts import OpenClaim, open_claim
from api.invoices.customer_loss_errors import CustomerLossErrorCode
from api.invoices.customer_loss_state import CustomerLossState
from api.invoices.matchable_statuses import is_owed_invoice_status
from api.invoices.overdue import is_invoice_overdue
from api.money import round_ore

LOSS_CLOSE_REASONS = ("insolvent", "bankrupt", "deceased", "moved_abroad")
"""Close reasons that say the customer cannot pay (Appendix A of the build spec)."""


def _is_real_invoice(invoice: Mapping[str, Any]) -> bool:
  document_type = invoice["document_type"]
  return (document_type if document_type is not None else "invoice") == "invoice" and not is_credit_note_document(invoice)


def _in_sek(invoice: Mapping[str, Any]) -> bool:
  return invoice["currency"] in (None, "SEK")


def customer_loss_menu_visible(invoice: Mapping[str, Any], latest_case: Mapping[str, Any] | None, today: str) -> bool:
  """The menu entry "Bokför kundförlust": on any overdue SEK invoice (with or without a case), and on an invoice whose collection case
  closed because the customer cannot pay."""
  if not _is_real_invoice(invoice) or not _in_sek(invoice):
    return False
  if not is_owed_invoice_status(invoice["status"]) or round_ore(invoice["remaining_amount"]) <= 0:
    return False
  closed_as_loss = latest_case is not None and not latest_case["is_open"] and latest_case["close_reason"] in LOSS_CLOSE_REASONS
  return is_invoice_overdue(invoice, today) or closed_as_loss


def open_claim_refusal(state: CustomerLossState) -> CustomerLossErrorCode | None:
  """Refusals shared by befarad and konstaterad: the claim must be a sent SEK invoice with something left to pay, without a ROT/RUT
  share (v1), and, when it reached the ledger, its remaining amount must match its voucher."""
  invoice = state.invoice
  if not _is_real_invoice(invoice):
    return "CUSTOMER_LOSS_INVOICE_NOT_OPEN"
  if not _in_sek(invoice):
    return "CUSTOMER_LOSS_CURRENCY_UNSUPPORTED"
  if not is_owed_invoice_status(invoice["status"]) or round_ore(invoice["remaining_amount"]) <= 0:
    return "CUSTOMER_LOSS_INVOICE_NOT_OPEN"
  if invoice["deduction_total"] > 0:
    return "CUSTOMER_LOSS_DEDUCTION_UNSUPPORTED"
  if not state.booked:
    # Faktureringsmetoden books every invoice as a fordran; one that is not booked yet (deferred booking) is booked first.
    return None if state.accounting_method == "cash" else "CUSTOMER_LOSS_INVOICE_NOT_BOOKED"
  return "CUSTOMER_LOSS_LEDGER_MISMATCH" if open_claim_on_ledger(state) is None else None


def open_claim_on_ledger(state: CustomerLossState) -> OpenClaim | None:
  """The open part of the claim a decision books (open_claim): what 151x still carries for the invoice, with its VAT. None when the
  ledger and the reskontra disagree. An invoice that never reached the ledger has only the reskontra's figure and no VAT on the
  ledger."""
  if not state.booked:
    return OpenClaim(round_ore(state.invoice["remaining_amount"]), [])
  return open_claim(
    open_vat=state.open_vat, basis=state.basis, paid=state.invoice["paid_amount"], remaining=state.invoice["remaining_amount"], ore=state.ore_rounding
  )
