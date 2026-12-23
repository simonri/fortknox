"""The business events of a customer invoice's verifikat, for the posting port (port of
src/lib/bookkeeping/invoice-business-events.ts): its registration (sale.invoiced), booked when it is issued, by the
deferred Bokför step or when a received självfaktura is registered, its kreditfaktura (sale.credited) and its payments
(sale.payment_received). Pure: built only while POSTING_EVENTS is shadow or strict, never while it is off.

The subject is the invoices row the verifikat books (a kreditfaktura is a row of its own), the party its customer by type
and id. Amounts are magnitudes (a kreditfaktura stores them negated): the total in the invoice's currency, the total in
SEK, and the utgående moms the invoice states in SEK under its vat_treatment. Under omvänd betalningsskyldighet and export
the invoice states none. The SEK figures are converted as the booking converts them (resolve_sek_amount_or_null): a SEK
invoice is its own SEK figure, a foreign one takes its *_sek twin, else the amount at the invoice's rate, and without
either has none rather than a guess. The total includes a ROT/RUT share: the sale is the whole price, and who pays which
part (1510 and 1513) stays in the lines. No category: an invoice row carries neither a category nor a booking template,
and an account is never read as a category. A key the TS left undefined is absent from `evidence`.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.money import Number, round_ore, to_double


class InvoicePostingContext(TypedDict, total=False):
  """What a door saw when it posted an invoice's verifikat: `link_basis`, resolved in its request."""

  link_basis: LinkBasisColumns | None


class InvoicePaymentPostingContext(InvoicePostingContext, total=False):
  """What a payment door saw. `settled_amount` is the debt the payment settles, in the invoice's currency: the amount
  applied to the invoice, as its invoice_payments row records it (an absorbed öre residual included, an excess booked on
  2420 not)."""

  settled_amount: Number | None


@dataclass(frozen=True, slots=True)
class InvoicePaymentLineFacts:
  """What the producer of the payment verifikat knows about its lines."""

  payment_account: str | None
  """The account the payment leg debits; None when the door names none (a person's own rows)."""
  generated: bool
  """The lines came from the payment generators (invoice_entries, invoice_payment_lines), not a person's own rows."""
  bank_line: bool
  """The verifikat books a matched bank line: money into the business."""


def _sek_magnitude(invoice: Mapping[str, Any], amount: Number, sek: Number | None) -> Number | None:
  """The SEK magnitude of an invoice amount, converted as the booking converts it, or None."""
  return resolve_sek_amount_or_null(abs(amount), None if sek is None else abs(sek), invoice.get("currency"), invoice.get("exchange_rate"))


def _stated_vat(invoice: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The utgående moms the invoice states, in SEK under its vat_treatment; none when there is none."""
  vat_sek = _sek_magnitude(invoice, invoice.get("vat_amount") or 0, invoice.get("vat_amount_sek"))
  return [{"tax": "vat", "treatment": invoice.get("vat_treatment"), "amount_sek": vat_sek}] if vat_sek is not None and vat_sek > 0 else []


def _evidence(context: InvoicePostingContext, **evidence: Any) -> tuple[dict[str, Any], str | None]:
  basis = context.get("link_basis")
  link_evidence = basis["link_evidence"] if basis else None
  stated = {**evidence, "link_basis": basis["link_basis"] if basis else None, "link_evidence": link_evidence}
  return {key: value for key, value in stated.items() if value is not None}, (link_evidence or {}).get("pending_operation_id")


def _invoice_event(kind: str, invoice: Mapping[str, Any], context: InvoicePostingContext, *, lines_from_rules: bool) -> dict[str, Any]:
  evidence, pending_operation_id = _evidence(context)
  return {
    "kind": kind,
    "idempotencyKey": f"{kind}:invoice:{invoice['id']}",
    "category": None,
    "occurredOn": invoice["invoice_date"],
    "subject": {"type": "invoice", "id": invoice["id"]},
    "party": {"type": "customer", "id": invoice["customer_id"]},
    "currency": invoice["currency"],
    "amount": abs(invoice["total"]),
    "amountSek": _sek_magnitude(invoice, invoice["total"], invoice.get("total_sek")),
    "taxAmounts": _stated_vat(invoice),
    "evidence": evidence,
    "pendingOperationId": pending_operation_id,
    # User-edited lines (the send dialog's) were written by a person, not by a rule: they name no rule version.
    "mappingVersion": posting_port.mapping_version("customerInvoice") if lines_from_rules else None,
    "jurisdiction": "SE",
  }


def invoice_registration_business_event(
  invoice: Mapping[str, Any], context: InvoicePostingContext | None = None, *, user_edited_lines: bool = False
) -> dict[str, Any]:
  """invoiceRegistrationBusinessEvent (sale.invoiced), dated the invoice date: under faktureringsmetoden the sale is booked
  at fakturadatum. One event per invoice: the idempotency key ties a retried issue or Bokför step to the event its first
  attempt recorded."""
  return _invoice_event("sale.invoiced", invoice, context or {}, lines_from_rules=not user_edited_lines)


def credit_note_business_event(credit_note: Mapping[str, Any], context: InvoicePostingContext | None = None) -> dict[str, Any]:
  """creditNoteBusinessEvent (sale.credited), dated the credit note's own date: the seller reduces utgående moms in the
  period of the kreditfaktura (ML 17 kap 22-23 §). The subject is the credit note row. One event per credit note: a
  refused issue is retried on the same row, which links to the event the first attempt recorded."""
  return _invoice_event("sale.credited", credit_note, context or {}, lines_from_rules=True)


def invoice_payment_business_event(
  invoice: Mapping[str, Any], input_: Mapping[str, Any], facts: InvoicePaymentLineFacts, context: InvoicePaymentPostingContext | None = None
) -> dict[str, Any]:
  """invoicePaymentBusinessEvent (sale.payment_received, for faktureringsmetoden's 1510 clearing and kontantmetoden's
  payment alike, the kontantfaktura paid at issue included), dated the payment: the verifikat's own date, the bank line's
  for a bank match. The subject is the invoice the payment settles, the party its customer. `input_` is the verifikat's
  engine input (entry_date, source_type, lines).

  Amounts are magnitudes: the debt settled in the invoice's currency (from the door), and the kronor that arrived on the
  payment account, read off the verifikat's own payment leg (an advance booked on 2420 included); none when the door names
  no payment account. Only a verifikat that books the sale at payment (invoice_cash_payment: kontantmetoden, a
  kontantfaktura) books utgående moms, so its event carries the moms the invoice states; a 1510 clearing carries none (the
  moms was the registration's). The generators' lines record their rule source; a person's own rows none."""
  context = context or {}
  settled = context.get("settled_amount")
  evidence, pending_operation_id = _evidence(context, direction="in" if facts.bank_line else None)
  return {
    "kind": "sale.payment_received",
    "category": None,
    "occurredOn": input_["entry_date"],
    "subject": {"type": "invoice", "id": invoice["id"]},
    "party": {"type": "customer", "id": invoice["customer_id"]},
    "currency": invoice["currency"],
    "amount": None if settled is None else abs(settled),
    "amountSek": _paid_into(input_["lines"], facts.payment_account),
    "taxAmounts": _stated_vat(invoice) if input_.get("source_type") == "invoice_cash_payment" else [],
    "evidence": evidence,
    "pendingOperationId": pending_operation_id,
    "mappingVersion": posting_port.mapping_version("customerPayment") if facts.generated else None,
    "jurisdiction": "SE",
  }


def _paid_into(lines: Sequence[Mapping[str, Any]], payment_account: str | None) -> Decimal | None:
  """The net debit on the payment account in the lines, or None without an account or a debit."""
  if not payment_account:
    return None
  total = 0.0
  for line in lines:
    if line["account_number"] == payment_account:
      total = total + to_double(line.get("debit_amount") or 0) - to_double(line.get("credit_amount") or 0)
  net = round_ore(total)
  return net if net > 0 else None
