"""The business events of the verifikat a posting function drafts and commits itself (port of
src/lib/bookkeeping/sql-posting-business-events.ts), for the posting port's SQL step: the producer records them and hands
their ids to the function, which links each draft before its number is drawn. Pure: built only while POSTING_EVENTS is
shadow or strict, never while it is off.

Each describes the same business act as the door that books it one at a time, so the kinds and shapes follow those
builders:
  bulk_book_transactions               bank.categorized per bank line (bank_line_booking_business_event)
  match_batch_allocate                 sale.payment_received / purchase.paid per allocation, as the bank match routes
  link_(supplier_)invoice_to_voucher   sale.payment_received / purchase.paid of the invoice, for its kursdifferens
  create_expense_payout_batch          expense.paid_out per claim
A samlingsverifikat books several business acts, so it gets one event per act, every one linked to it. The IB cascade's
events are the SIE import's (import-business-events.ts).

A key the TS left undefined is absent from `evidence`.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.bookkeeping import posting_port
from api.bookkeeping.bank_line_business_events import bank_line_booking_business_event
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.currency.currency_utils import is_ledger_currency
from api.money import Number, from_double, to_double


class BatchAllocationInvoice(TypedDict):
  currency: str | None
  remaining_amount: Number | None
  total: Number


class BatchAllocationFacts(TypedDict):
  """One allocation of match_batch_allocate, with what the event needs of its invoice: `party_id` the customer or
  supplier, `amount` the allocation in the bank line's currency, as the request states it."""

  kind: Literal["customer_invoice", "supplier_invoice"]
  invoice_id: str
  party_id: str
  amount: Number
  invoice: BatchAllocationInvoice


class VoucherLinkFacts(TypedDict):
  """A foreign-currency invoice a posted verifikat is linked to as its payment: `remaining` what the invoice had left
  before the link, in its currency, `voucher_date` the linked verifikat's date, the kursdifferens verifikat's own."""

  side: Literal["customer", "supplier"]
  invoice_id: str
  party_id: str
  currency: str | None
  remaining: Number
  voucher_date: str


class PayoutClaimFacts(TypedDict):
  """A registered utlägg as create_expense_payout_batch repays it."""

  id: str
  employee_id: str | None
  amount_sek: Number
  document_id: str | None


def _evidence(link_basis: LinkBasisColumns, **facts: Any) -> dict[str, Any]:
  evidence = {**facts, "link_basis": link_basis["link_basis"], "link_evidence": link_basis["link_evidence"]}
  return {key: value for key, value in evidence.items() if value is not None}


def _pending_operation_id(link_basis: LinkBasisColumns) -> str | None:
  return (link_basis["link_evidence"] or {}).get("pending_operation_id")


def _magnitude(amount: Number) -> Decimal:
  return from_double(abs(to_double(amount)))


def _payment_parties(customer: bool, invoice_id: str, party_id: str) -> dict[str, Any]:
  return {
    "kind": "sale.payment_received" if customer else "purchase.paid",
    "subject": {"type": "invoice" if customer else "supplier_invoice", "id": invoice_id},
    "party": {"type": "customer" if customer else "supplier", "id": party_id},
    "mappingVersion": posting_port.mapping_version("customerPayment" if customer else "supplierPayment"),
  }


def bulk_booked_bank_line_business_event(transaction: Mapping[str, Any], *, link_basis: LinkBasisColumns, template_id: str | None = None) -> dict[str, Any]:
  """bulkBookedBankLineBusinessEvent: a bank line booked into a samlingsverifikat (kind bank.categorized), the book
  route's event for the same bank line. The person typed the lines (no rule, no mapping version), or chose a booking
  template, which is evidence and names the template rule's version."""
  event = bank_line_booking_business_event(transaction, {"link_basis": link_basis})
  if not template_id:
    return event
  return {
    **event,
    "evidence": {**event["evidence"], "template_id": template_id},
    "mappingVersion": posting_port.mapping_version("bookingTemplate"),
  }


def batch_allocation_settled_amount(facts: BatchAllocationFacts, transaction_currency: str) -> Decimal:
  """batchAllocationSettledAmount: the debt an allocation settles in the invoice's currency, as match_batch_allocate
  records it on the payment row: an invoice in the bank line's currency is settled by the allocation, or in full when the
  difference is öresavrundning (under one krona, booked on 3740); an invoice in another currency is settled in full (the
  difference is kursdifferens, booked on 3960/7960)."""
  invoice = facts["invoice"]
  remaining = invoice["total"] if invoice["remaining_amount"] is None else invoice["remaining_amount"]
  currency = transaction_currency if invoice["currency"] is None else invoice["currency"]
  if currency != transaction_currency:
    return _magnitude(remaining)
  return _magnitude(remaining if ore_settlement_residual(remaining, facts["amount"]) != 0 else facts["amount"])


def batch_allocation_business_event(facts: BatchAllocationFacts, transaction: Mapping[str, Any], link_basis: LinkBasisColumns) -> dict[str, Any]:
  """batchAllocationBusinessEvent: one allocation of a batch allocation (sale.payment_received for a customer invoice,
  purchase.paid for a supplier invoice), dated the bank line ({date, currency}): the invoice is the subject, its customer
  or supplier the party. Amounts are magnitudes: the debt settled in the invoice's currency and the kronor of the bank
  line this invoice took, when the bank line is in the ledger currency. No moms: the clearing books none. The lines are
  match_batch_allocate's rule."""
  customer = facts["kind"] == "customer_invoice"
  bank_currency, invoice_currency = transaction["currency"], facts["invoice"]["currency"]
  settled_in = bank_currency if bank_currency is not None else (invoice_currency if invoice_currency is not None else "")
  return {
    **_payment_parties(customer, facts["invoice_id"], facts["party_id"]),
    "category": None,
    "occurredOn": transaction["date"],
    "currency": bank_currency if invoice_currency is None else invoice_currency,
    "amount": batch_allocation_settled_amount(facts, settled_in),
    "amountSek": _magnitude(facts["amount"]) if is_ledger_currency(bank_currency) else None,
    "taxAmounts": [],
    "evidence": _evidence(link_basis, direction="in" if customer else "out"),
    "pendingOperationId": _pending_operation_id(link_basis),
    "jurisdiction": "SE",
  }


def voucher_link_kursdifferens_business_event(facts: VoucherLinkFacts, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """voucherLinkKursdifferensBusinessEvent: the payment a voucher link records, for the kursdifferens verifikat the link
  functions post when a foreign-currency invoice is settled by a plain-kronor verifikat at another rate, dated the linked
  verifikat. That settlement is always in full, so the amount is what the invoice had left; the kronor are the linked
  verifikat's own, not this one's, and stay off the event."""
  return {
    **_payment_parties(facts["side"] == "customer", facts["invoice_id"], facts["party_id"]),
    "category": None,
    "occurredOn": facts["voucher_date"],
    "currency": facts["currency"],
    "amount": _magnitude(facts["remaining"]) if facts["currency"] else None,
    "amountSek": None,
    "taxAmounts": [],
    "evidence": _evidence(link_basis),
    "pendingOperationId": _pending_operation_id(link_basis),
    "jurisdiction": "SE",
  }


def expense_payout_business_event(claim: PayoutClaimFacts, *, payout_date: str, bank_line: bool, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """expensePayoutBusinessEvent: one utlägg repaid by a payout transfer (kind expense.paid_out), dated the payout: the
  claim is the subject, the claimant a party only as an employee (an owner's claim names nobody). The amount is the
  kronor repaid; the claim keeps no other. A payout matched to its bank transfer (`bank_line`) moved money out. The
  liability to cash lines are the utlägg rule's."""
  return {
    "kind": "expense.paid_out",
    "category": None,
    "occurredOn": payout_date,
    "subject": {"type": "expense_claim", "id": claim["id"]},
    "party": {"type": "employee", "id": claim["employee_id"]} if claim["employee_id"] else None,
    "amountSek": _magnitude(claim["amount_sek"]),
    "taxAmounts": [],
    "evidence": _evidence(link_basis, direction="out" if bank_line else None, document_id=claim["document_id"]),
    "pendingOperationId": _pending_operation_id(link_basis),
    "mappingVersion": posting_port.mapping_version("expenseClaim"),
    "jurisdiction": "SE",
  }
