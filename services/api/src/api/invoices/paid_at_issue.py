"""src/lib/invoices/paid-at-issue.ts (ported early by invoicing.delta.02): the kontantfaktura, a faktura paid at the
moment it is issued (Swish, card, Klarna, cash at the counter), so the document is also the customer's receipt. The sale
and the payment are one affärshändelse, booked as one verifikat on the fakturadatum: the payment account debit against
revenue and output VAT, with no kundfordran in between, in either accounting method. The issue step books nothing of its
own for it; the payment that settles it at issue books the cash entry."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.bookkeeping.accruals_accounts import item_has_accrual
from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.invoices.payment_date import future_payment_date_refusal

# DEFAULT_PAYMENT_ACCOUNT of lib/webshop-orders/booking-lines.ts (webshops.api.05): 1686 Fordringar för kontokort och
# kuponger, the claim on a card acquirer or payment provider from the sale until its payout.
DEFAULT_PAYMENT_ACCOUNT = "1686"

type PaidAtIssueBlockReason = Literal["custom_lines", "not_invoice", "credit_note", "self_billed", "periodisering", "dated_ahead"]


def is_paid_at_issue_account(account_number: str | None, provider_accounts: Sequence[str] = ()) -> bool:
  """isPaidAtIssueAccount: a cash ledger (19xx), 1686, or an account one of the company's webshop stores books a payment
  method to (`provider_accounts`; a door that has not read them allows 19xx and 1686 only)."""
  if not account_number:
    return False
  return is_cash_ledger(account_number) or account_number == DEFAULT_PAYMENT_ACCOUNT or account_number in provider_accounts


def paid_at_issue_block_reason(invoice: Mapping[str, Any], *, custom_lines: Sequence[Any] | None = None) -> PaidAtIssueBlockReason | None:
  """paidAtIssueBlockReason: why this document cannot be issued as already paid, or None when it can. The one rule every
  door applies. `periodisering`: the cash entry books revenue directly, so a periodised line would lose its schedule;
  `dated_ahead`: the payment takes the invoice date, and a payment is never dated ahead of today."""
  if custom_lines is not None:
    return "custom_lines"
  if invoice.get("document_type") and invoice["document_type"] != "invoice":
    return "not_invoice"
  if is_credit_note_document(invoice):
    return "credit_note"
  if invoice.get("is_self_billed"):
    return "self_billed"
  if any(item_has_accrual(item) for item in invoice.get("items") or []):
    return "periodisering"
  if invoice.get("invoice_date") and future_payment_date_refusal(str(invoice["invoice_date"])[:10]):
    return "dated_ahead"
  return None
