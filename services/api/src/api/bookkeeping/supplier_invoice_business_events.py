"""The business events of a supplier invoice's verifikat, for the posting port (port of
src/lib/bookkeeping/supplier-invoice-business-events.ts): its registration (purchase.registered), its credit note
(purchase.credited), the stornos the doors make of them (ledger.storno) and its payments (purchase.paid). Pure: built
only while POSTING_EVENTS is shadow or strict, never while it is off.

The subject is the supplier_invoices row the verifikat books (a credit note is a row of its own, which names the original
in credited_invoice_id), the party its supplier. Amounts are magnitudes: the payable in the invoice's currency, total_sek
when the row has it, and the moms the invoice states (vat_amount_sek) under its vat_treatment. Under omvänd
skattskyldighet the invoice states none: the self-assessed pair stays in the lines. No category: a supplier invoice row
carries neither a category nor a booking template, and an account is never read as a category.

A key the TS left undefined is absent from `evidence`.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.money import Number, from_double, round_ore, to_double


class SupplierInvoicePostingContext(TypedDict, total=False):
  """What a door saw when it posted a supplier invoice's verifikat: `link_basis` the basis resolved in its request,
  `inbox_item_id` the inbox item the registration or the credit started from."""

  link_basis: LinkBasisColumns | None
  inbox_item_id: str | None


class SupplierPaymentPostingContext(TypedDict, total=False):
  """What a payment door saw when it posted a supplier invoice's payment verifikat: `link_basis` the basis resolved in
  its request, `settled_amount` the debt the payment settles in the invoice's currency, the supplier_invoice_payments
  row's amount (an absorbed öre residual included, a bank fee not)."""

  link_basis: LinkBasisColumns | None
  settled_amount: Number | None


def _magnitude(amount: Number | None) -> Decimal | None:
  return None if amount is None else from_double(abs(to_double(amount)))


def _present(evidence: Mapping[str, Any]) -> dict[str, Any]:
  return {key: value for key, value in evidence.items() if value is not None}


def _basis_evidence(basis: LinkBasisColumns | None) -> dict[str, Any]:
  return {"link_basis": basis["link_basis"] if basis else None, "link_evidence": basis["link_evidence"] if basis else None}


def _pending_operation_id(basis: LinkBasisColumns | None) -> str | None:
  return ((basis["link_evidence"] if basis else None) or {}).get("pending_operation_id")


def _stated_vat(invoice: Mapping[str, Any]) -> list[dict[str, Any]]:
  vat = _magnitude(invoice.get("vat_amount_sek"))
  return [{"tax": "vat", "treatment": invoice.get("vat_treatment"), "amount_sek": vat}] if vat is not None and vat > 0 else []


def _document_event(kind: str, invoice: Mapping[str, Any], context: SupplierInvoicePostingContext | None) -> dict[str, Any]:
  context = context or {}
  basis = context.get("link_basis")
  return {
    "kind": kind,
    "category": None,
    "occurredOn": invoice["invoice_date"],
    "subject": {"type": "supplier_invoice", "id": invoice["id"]},
    "party": {"type": "supplier", "id": invoice["supplier_id"]},
    "currency": invoice["currency"],
    "amount": _magnitude(invoice["total"]),
    "amountSek": _magnitude(invoice.get("total_sek")),
    "taxAmounts": _stated_vat(invoice),
    "evidence": _present({"document_id": invoice.get("document_id"), "inbox_item_id": context.get("inbox_item_id"), **_basis_evidence(basis)}),
    "pendingOperationId": _pending_operation_id(basis),
    "mappingVersion": posting_port.mapping_version("supplierInvoice"),
    "jurisdiction": "SE",
  }


def supplier_invoice_registration_business_event(invoice: Mapping[str, Any], context: SupplierInvoicePostingContext | None = None) -> dict[str, Any]:
  """supplierInvoiceRegistrationBusinessEvent: the registration verifikat's event (purchase.registered), dated the
  invoice date. One event per invoice: the idempotency key ties a retried Bokför step to the event its first attempt
  recorded."""
  return {**_document_event("purchase.registered", invoice, context), "idempotencyKey": f"purchase.registered:supplier_invoice:{invoice['id']}"}


def supplier_credit_note_business_event(credit_note: Mapping[str, Any], context: SupplierInvoicePostingContext | None = None) -> dict[str, Any]:
  """supplierCreditNoteBusinessEvent: the credit note verifikat's event (purchase.credited), dated the credit note's own
  date: the buyer reduces ingående moms in the period of the kreditfaktura (ML 17 kap 22-23 §). The subject is the credit
  note row."""
  return _document_event("purchase.credited", credit_note, context)


def supplier_invoice_storno_business_event(supplier_invoice_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """supplierInvoiceStornoBusinessEvent: the event of a storno a door makes of a supplier invoice's verifikat (kind
  ledger.storno, linked with role reversal), dated the day it is made: the subject is the row whose verifikat is reversed
  (the invoice, or the credit note). No party, no amount and no rule version: a storno mirrors its original's lines."""
  return {
    "kind": "ledger.storno",
    "occurredOn": occurred_on,
    "subject": {"type": "supplier_invoice", "id": supplier_invoice_id},
    "evidence": _present(_basis_evidence(link_basis)),
    "pendingOperationId": _pending_operation_id(link_basis),
    "jurisdiction": "SE",
  }


def supplier_invoice_payment_business_event(
  invoice: Mapping[str, Any],
  entry: Mapping[str, Any],
  *,
  payment_account: str | None,
  generated: bool,
  bank_line: bool,
  context: SupplierPaymentPostingContext | None = None,
) -> dict[str, Any]:
  """supplierInvoicePaymentBusinessEvent: the payment verifikat's event (purchase.paid, for faktureringsmetoden's 2440
  clearing and kontantmetoden's payment alike), dated the verifikat ({entry_date, source_type, lines}).

  Amounts are magnitudes: the debt settled in the invoice's currency (from the door), and the kronor that left the
  payment account, read off the verifikat's own payment leg (the bank fee on top included); none when the door names no
  payment account. Only kontantmetoden books moms at payment: its event carries the moms the invoice states; a 2440
  clearing carries none. `generated` says the lines came from the payment generators (supplier_invoice_entries), which
  record their rule source; a person's own rows none. `bank_line` says the verifikat books a matched bank line."""
  context = context or {}
  basis = context.get("link_basis")
  return {
    "kind": "purchase.paid",
    "category": None,
    "occurredOn": entry["entry_date"],
    "subject": {"type": "supplier_invoice", "id": invoice["id"]},
    "party": {"type": "supplier", "id": invoice["supplier_id"]},
    "currency": invoice["currency"],
    "amount": _magnitude(context.get("settled_amount")),
    "amountSek": _paid_out_of(entry["lines"], payment_account),
    "taxAmounts": _stated_vat(invoice) if entry["source_type"] == "supplier_invoice_cash_payment" else [],
    "evidence": _present({"direction": "out" if bank_line else None, **_basis_evidence(basis)}),
    "pendingOperationId": _pending_operation_id(basis),
    "mappingVersion": posting_port.mapping_version("supplierPayment") if generated else None,
    "jurisdiction": "SE",
  }


def _paid_out_of(lines: Sequence[Mapping[str, Any]], payment_account: str | None) -> Decimal | None:
  """The net credit on the payment account in the lines, or None without an account or a credit."""
  if not payment_account:
    return None
  net = 0.0
  for line in lines:
    if line["account_number"] == payment_account:
      net = net + to_double(line.get("credit_amount") or 0) - to_double(line.get("debit_amount") or 0)
  paid = round_ore(net)
  return paid if paid > 0 else None
