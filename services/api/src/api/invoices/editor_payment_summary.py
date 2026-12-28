"""Port of src/lib/invoices/editor/payment-summary.ts: the invoice editor's Betalning section.

ONE line that says what the customer is asked to pay to and which QR code prints ("SEB · Bankgiro 5432-1098 med OCR
· QR-kod för bankapp"), at most one reason line when something the user might expect is missing, and the terms line.
Built from the functions the PDF uses (build_invoice_payment_rows, resolve_invoice_payment_qr), so the line never
promises what the page does not print. Pure.

The browser renders these in Accounted (PaymentSummary): its copy is apps/web/src/lib/invoices/editor/payment-summary.ts,
which also holds foreignPayeeChoice and foreignPayeeChoiceForDraft (what the editor and the send dialog offer; no
server caller).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.zod import js_trim
from api.invoices.fine_print import invoice_fine_print
from api.invoices.payment_accounts import company_with_invoice_payment_account, has_usable_invoice_payment_account, resolve_invoice_payment_account
from api.invoices.payment_qr import ResolvedInvoicePaymentQr, resolve_invoice_payment_qr
from api.invoices.payment_rows import InvoicePaymentRow, build_invoice_payment_rows, prints_payable_row

# The rows the summary names as the way to pay: an account or a number (the reference, BIC and routing rows only
# qualify one; the payment link has its own part).
METHOD_KEYS = frozenset(("bankgiro", "plusgiro", "bank_account", "swish", "iban"))


@dataclass(frozen=True, slots=True)
class EditorPaymentSummary:
  # The payee's bank ("SEB"); None when the account names none.
  bank_name: str | None
  # The printed ways to pay, in the PDF's order.
  methods: list[InvoicePaymentRow]
  # The printed payment reference: the OCR number, or the invoice number as a message.
  reference: Literal["ocr", "message"]
  # A payment link prints, or is created at send.
  payment_link: Literal["printed", "auto"] | None
  qr: ResolvedInvoicePaymentQr
  # The send has no payee: no usable account is stored for the currency, or nothing payable prints.
  payee_missing: bool
  # The stored account could be paid to (the details exist but are hidden).
  stored_account_usable: bool


def _clean(value: str | None) -> str | None:
  trimmed = js_trim(value) if value is not None else None
  return trimmed or None


def build_editor_payment_summary(input_: Mapping[str, Any]) -> EditorPaymentSummary:
  """buildEditorPaymentSummary. `input_`: {settings, currency, payee (the invoice's Betalas till, None = the company
  default), invoice {invoice_number, document_type, total, deduction_total, ore_rounding, qr_mode, payment_link_url,
  due_date, invoice_date}, customer {customer_type?, country?} | None, lang, autoPaymentLink}."""
  settings = input_["settings"]
  currency = input_["currency"]
  payee = input_.get("payee")
  invoice = input_["invoice"]
  account = resolve_invoice_payment_account(settings, currency, payee)
  company = company_with_invoice_payment_account(settings, currency, payee)
  link = _clean(invoice.get("payment_link_url"))
  rows = build_invoice_payment_rows(
    company=company, invoice={"invoice_number": invoice.get("invoice_number"), "currency": currency, "payment_link_url": link}, lang=input_["lang"]
  )
  methods = [row for row in rows if row.key in METHOD_KEYS]
  reference: Literal["ocr", "message"] = "ocr" if any(row.key == "ocr" for row in rows) else "message"
  qr = resolve_invoice_payment_qr(
    invoice={
      "total": invoice["total"],
      "currency": currency,
      "document_type": invoice["document_type"],
      "status": "draft",
      "credited_invoice_id": None,
      "deduction_total": invoice["deduction_total"],
      "ore_rounding": invoice["ore_rounding"],
      "qr_mode": invoice.get("qr_mode"),
      "invoice_number": invoice.get("invoice_number"),
      "invoice_date": invoice.get("invoice_date"),
      "due_date": invoice.get("due_date"),
      "payment_link_url": link,
    },
    company=company,
    customer=input_.get("customer"),
    lang=input_["lang"],
  )
  stored_account_usable = has_usable_invoice_payment_account(account, currency)
  return EditorPaymentSummary(
    bank_name=_clean((account or {}).get("bank_name")),
    methods=methods,
    reference=reference,
    payment_link="printed" if link else "auto" if input_.get("autoPaymentLink") else None,
    qr=qr,
    payee_missing=not stored_account_usable or not prints_payable_row(rows),
    stored_account_usable=stored_account_usable,
  )


_METHOD_PART_KEYS = {
  "bankgiro": "method_bankgiro",
  "plusgiro": "method_plusgiro",
  "bank_account": "method_bank_account",
  "swish": "method_swish",
  "iban": "method_iban",
}

_QR_PART_KEYS = {"bank_app": "qr_bank_app", "swish": "qr_swish", "payment_link": "qr_payment_link"}


def _method_value(row: InvoicePaymentRow, bank_name: str | None) -> str:
  """The number a method part shows: the bank account without its bank name (that leads the line)."""
  if row.key == "bank_account" and bank_name and row.value.startswith(f"{bank_name}, "):
    return row.value[len(bank_name) + 2 :]
  return row.value


def describe_editor_payment_summary(summary: EditorPaymentSummary) -> list[dict[str, Any]]:
  """describeEditorPaymentSummary: the summary line piece by piece, as SummaryPart {kind: 'text', text} | {kind:
  'key', key, values?} (keys of invoice_editor_pay) | {kind: 'others', methods}. Empty when nothing prints."""
  if summary.payee_missing:
    return []
  parts: list[dict[str, Any]] = []
  if summary.methods:
    first, others = summary.methods[0], summary.methods[1:]
    if summary.bank_name:
      parts.append({"kind": "text", "text": summary.bank_name})
    with_ocr = summary.reference == "ocr" and first.key in ("bankgiro", "plusgiro")
    key = _METHOD_PART_KEYS[first.key]
    parts.append({"kind": "key", "key": f"{key}_ocr" if with_ocr else key, "values": {"number": _method_value(first, summary.bank_name)}})
    if others:
      parts.append({"kind": "others", "methods": [row.key for row in others]})
    if summary.reference == "message":
      parts.append({"kind": "key", "key": "reference_message"})
  if summary.payment_link == "printed":
    parts.append({"kind": "key", "key": "link_printed"})
  elif summary.payment_link == "auto":
    parts.append({"kind": "key", "key": "link_auto"})
  if summary.qr.kind:
    parts.append({"kind": "key", "key": _QR_PART_KEYS[summary.qr.kind]})
  return parts


_REASONS: dict[str, tuple[str, str | None] | None] = {
  "mode_none": None,
  "not_payable": None,
  "partly_paid": None,
  # Bankgirot debits an Autogiro invoice: no code is the point, not a gap.
  "autogiro": None,
  "nothing_due": ("reason_nothing_due", None),
  "currency_not_sek": ("reason_currency", None),
  "no_org_number": ("reason_no_org_number", None),
  "invalid_giro": ("reason_invalid_giro", "fix_account"),
  "no_invoice_number": ("reason_no_number", None),
  "incomplete_details": ("reason_incomplete", None),
  "no_swish": ("reason_no_swish", "open_panel"),
  "invalid_swish": ("reason_invalid_swish", None),
  "swish_hidden": ("reason_swish_hidden", "open_panel"),
  "no_payment_link": ("reason_no_link", "open_panel"),
  "foreign_customer": ("reason_foreign_customer", None),
}


def payment_reason(summary: EditorPaymentSummary, ctx: Mapping[str, Any]) -> dict[str, Any] | None:
  """paymentReason: the one reason line under the summary ({key, action: 'add_account' | 'fix_account' | 'open_panel' | None}), or None
  when nothing needs saying. `ctx`: {lang, showOcr}."""
  if summary.payee_missing:
    return {"key": "reason_details_hidden", "action": "open_panel"} if summary.stored_account_usable else None
  qr = summary.qr
  if qr.kind:
    return None
  # A Stripe link made at send prints its code then, whatever kept the other codes out.
  if (
    summary.payment_link == "auto"
    and qr.mode in ("auto", "payment_link")
    and qr.reason != "mode_none"
    and qr.reason != "not_payable"
    and qr.reason != "nothing_due"
  ):
    return {"key": "reason_link_at_send", "action": None}
  # OCR and the bank-app code both need a giro; a bank account alone still prints.
  if qr.reason in ("no_printed_giro", "bank_account_only"):
    key = "reason_no_giro" if qr.reason == "no_printed_giro" else "reason_bank_account_only"
    return {"key": f"{key}_ocr" if ctx.get("lang") == "sv" and ctx.get("showOcr") else key, "action": "add_account"}
  found = _REASONS.get(qr.reason or "")
  return None if found is None else {"key": found[0], "action": found[1]}


def payment_terms_texts(settings: Mapping[str, Any] | None, lang: str = "sv", *, late_interest_invoice: bool = False) -> list[str]:
  """paymentTermsTexts: Betalningsvillkor, then Dröjsmålsränta, each its first line, in the document's language as the
  PDF prints them (invoice_fine_print: the English text on an English invoice, else the Swedish one). Empty when the
  company has set neither."""
  fine_print = invoice_fine_print(settings, lang, late_interest_invoice=late_interest_invoice)
  cleaned = [_clean(text.split("\n")[0] if text is not None else None) for text in (fine_print.credit_terms, fine_print.late_fee)]
  return [text for text in cleaned if text is not None]
