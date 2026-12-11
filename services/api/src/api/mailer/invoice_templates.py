"""Invoice and payment-confirmation mail templates; port of src/lib/email/invoice-templates.ts.

`invoice`, `customer` and `company` are the rows as mappings (invoices, customers, company_settings columns), the
shapes the TS types describe. Interpolated values print as a JS template literal prints them (None is "null").
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from api.common.dates import today_iso_stockholm
from api.common.format import format_date, get_company_display_name, intl_decimal
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.invoices import service as invoicing
from api.invoices.payment_rows import INVOICE_AUTOGIRO_TEXT, invoice_autogiro_payer_number
from api.invoices.seller_registered_office import seller_registered_office
from api.mailer.user_text import apply_placeholders, escape_html, sanitize_subject_line, user_text_to_html

type EmailLang = Literal["sv", "en"]
type Row = Mapping[str, Any]


def js_str(value: Any) -> str:
  """`${value}` of a JS template literal: null is "null", a number prints as JS prints it."""
  if value is None:
    return "null"
  if isinstance(value, bool):
    return "true" if value else "false"
  if isinstance(value, int | float):
    return js_number(value)
  if hasattr(value, "is_finite"):  # Decimal
    return js_number(float(value))
  return str(value)


@dataclass(frozen=True, slots=True)
class _Labels:
  doc_invoice: str
  doc_credit_note: str
  doc_proforma: str
  doc_quote: str
  doc_delivery_note: str
  html_lang: str
  document_from: Callable[[str, str], str]
  document_number: Callable[[str], str]
  document_date: Callable[[str], str]
  due_date: str
  valid_until: str
  greeting: Callable[[str], str]
  body_credit_note: str
  body_invoice: str
  body_quote: Callable[[str], str]
  questions_quote: str
  to_pay: str
  # A quote is not a payment request, so its grand total is a neutral sum.
  total_quote: str
  pay_online: str
  # The payment rows carry their own labels, shared with the PDF (api.invoices payment rows).
  payment_heading: str
  questions: str
  sincerely: str
  org_no: str
  registered_office: str
  vat: str
  f_skatt: str
  document_summary: Callable[[str], str]
  subject_from: Callable[[str, str, str], str]
  # Resend of an emailed invoice (crm#1339)
  copy_subject_prefix: str
  copy_notice: Callable[[str, str, str | None], str]
  # Payment confirmation (#1693)
  confirmation_subject: Callable[[str, str], str]
  confirmation_heading: Callable[[str], str]
  confirmation_body: Callable[[str], str]
  confirmation_paid_on: str
  confirmation_paid_amount: str
  confirmation_questions: str


# Customer-facing labels. Statutory chapter references stay intact in both locales. format_currency() keeps the
# Swedish "kr" symbol for in-app financial UI; here the ISO code is used so a non-Swedish recipient understands the
# unit.
LABELS: dict[str, _Labels] = {
  "sv": _Labels(
    doc_invoice="Faktura",
    doc_credit_note="Kreditfaktura",
    doc_proforma="Proformafaktura",
    doc_quote="Offert",
    doc_delivery_note="Följesedel",
    html_lang="sv",
    document_from=lambda doc, sender: f"{doc} från {sender}",
    document_number=lambda doc: f"{doc}nummer:",
    document_date=lambda doc: f"{doc}datum:",
    due_date="Förfallodatum:",
    valid_until="Giltig till:",
    greeting=lambda first_name: f"Hej{f' {first_name}' if first_name else ''},",
    body_credit_note="Bifogat hittar du en kreditfaktura som korrigerar en tidigare faktura.",
    body_invoice="Tack för ditt förtroende! Bifogat hittar du din faktura.",
    body_quote=lambda valid_until: f"Tack för ditt intresse! Bifogat hittar du vår offert. Offerten är giltig till {valid_until}.",
    questions_quote="Har du frågor om offerten? Svara direkt på detta mejl så hjälper vi dig.",
    to_pay="Att betala:",
    total_quote="Summa:",
    pay_online="Betala online",
    payment_heading="Betalningsinformation",
    questions="Har du frågor om fakturan? Svara direkt på detta mejl så hjälper vi dig.",
    sincerely="Med vänliga hälsningar,",
    org_no="Org.nr:",
    registered_office="Säte:",
    vat="VAT:",
    f_skatt="Innehar F-skattsedel",
    document_summary=lambda doc: f"{doc.lower()}sammanfattning:",
    subject_from=lambda doc, num, sender: f"{doc} {num} från {sender}",
    copy_subject_prefix="Kopia: ",
    copy_notice=lambda doc, num, sent_on: (
      f"Det här är en kopia av {doc.lower()} {num} som skickades {sent_on}." if sent_on else f"Det här är en kopia av {doc.lower()} {num}."
    ),
    confirmation_subject=lambda num, sender: f"Betalningsbekräftelse för faktura {num} från {sender}",
    confirmation_heading=lambda sender: f"Betalningsbekräftelse från {sender}",
    confirmation_body=lambda num: f"Tack för din betalning! Vi bekräftar att faktura {num} är betald i sin helhet. Bifogat hittar du en betalningsbekräftelse.",
    confirmation_paid_on="Betald:",
    confirmation_paid_amount="Betalt belopp:",
    confirmation_questions="Har du frågor om betalningen? Svara direkt på detta mejl så hjälper vi dig.",
  ),
  "en": _Labels(
    doc_invoice="Invoice",
    doc_credit_note="Credit note",
    doc_proforma="Proforma invoice",
    doc_quote="Quote",
    doc_delivery_note="Delivery note",
    html_lang="en",
    document_from=lambda doc, sender: f"{doc} from {sender}",
    document_number=lambda doc: f"{doc} number:",
    document_date=lambda doc: f"{doc} date:",
    due_date="Due date:",
    valid_until="Valid until:",
    greeting=lambda first_name: f"Hi{f' {first_name}' if first_name else ''},",
    body_credit_note="Attached you will find a credit note that corrects an earlier invoice.",
    body_invoice="Thank you for your business. Attached you will find your invoice.",
    body_quote=lambda valid_until: f"Thank you for your interest. Attached you will find our quote. The quote is valid until {valid_until}.",
    questions_quote="Questions about the quote? Reply directly to this email and we will help you.",
    to_pay="Total due:",
    total_quote="Total:",
    pay_online="Pay online",
    payment_heading="Payment information",
    questions="Questions about the invoice? Reply directly to this email and we will help you.",
    sincerely="Kind regards,",
    org_no="Reg. no.:",
    registered_office="Registered office:",
    vat="VAT:",
    # Statutory Swedish phrase: kept verbatim in both locales. F-skatt is a Swedish tax-authority designation;
    # translating it has no legal standing.
    f_skatt="Innehar F-skattsedel",
    document_summary=lambda doc: f"{doc} summary:",
    subject_from=lambda doc, num, sender: f"{doc} {num} from {sender}",
    copy_subject_prefix="Copy: ",
    copy_notice=lambda doc, num, sent_on: (
      f"This is a copy of {doc.lower()} {num}, sent on {sent_on}." if sent_on else f"This is a copy of {doc.lower()} {num}."
    ),
    confirmation_subject=lambda num, sender: f"Payment confirmation for invoice {num} from {sender}",
    confirmation_heading=lambda sender: f"Payment confirmation from {sender}",
    confirmation_body=lambda num: f"Thank you for your payment. We confirm that invoice {num} has been paid in full. A payment confirmation is attached.",
    confirmation_paid_on="Paid on:",
    confirmation_paid_amount="Amount paid:",
    confirmation_questions="Questions about the payment? Reply directly to this email and we will help you.",
  ),
}


def _registered_office_html(company: Row, labels: _Labels) -> str:
  """The footer's säte segment (crm#1604), the same value the PDF footer prints. Empty when none is set."""
  office = seller_registered_office(company)
  return f" | {labels.registered_office} {escape_html(office)}" if office else ""


# Placeholder keys available in company-editable email texts (company_settings.invoice_email_texts). Rendered as a
# legend in the settings UI.
INVOICE_EMAIL_PLACEHOLDER_KEYS = ("fakturanummer", "kundnamn", "förnamn", "företag", "förfallodatum", "belopp")

# Display strings for the settings UI's input placeholders. subject and greeting are functions in LABELS, so their
# pattern form is hand-written here; body/signoff reference LABELS directly so they cannot drift from the defaults.
INVOICE_EMAIL_DEFAULT_TEXTS: dict[str, dict[str, str]] = {
  "sv": {
    "subject": "Faktura {fakturanummer} från {företag}",
    "greeting": "Hej {förnamn},",
    "body": LABELS["sv"].body_invoice,
    "signoff": LABELS["sv"].sincerely,
  },
  "en": {
    "subject": "Invoice {fakturanummer} from {företag}",
    "greeting": "Hi {förnamn},",
    "body": LABELS["en"].body_invoice,
    "signoff": LABELS["en"].sincerely,
  },
}


def _resolve_lang(customer: Row) -> EmailLang:
  return "en" if customer.get("language") == "en" else "sv"


def _doc_type(invoice: Row) -> str:
  return invoice.get("document_type") or "invoice"


def _is_standard_invoice(invoice: Row) -> bool:
  """Custom texts apply ONLY to standard invoices. Credit notes, proforma, quotes and delivery notes always use the
  stock texts: a custom "Tack för ditt förtroende..." body or "Faktura..." subject would be wrong on those."""
  return _doc_type(invoice) == "invoice" and not invoice.get("credited_invoice_id")


def _get_document_label(invoice: Row, lang: EmailLang) -> str:
  labels = LABELS[lang]
  if invoice.get("credited_invoice_id"):
    return labels.doc_credit_note
  doc_type = _doc_type(invoice)
  if doc_type == "proforma":
    return labels.doc_proforma
  if doc_type == "quote":
    return labels.doc_quote
  if doc_type == "delivery_note":
    return labels.doc_delivery_note
  return labels.doc_invoice


def _quote_valid_until(invoice: Row) -> str:
  """A quote's expiry: valid_until is authoritative, due_date only mirrors it (the column is NOT NULL), so fall back
  to it for rows written before valid_until existed."""
  return format_date(invoice.get("valid_until") or invoice.get("due_date"))


def format_currency_for_customer(amount: Any, currency: Any, lang: EmailLang) -> str:
  """The customer-facing total with the explicit ISO code ("1 234,56 SEK"), grouped as the mail's language reads
  numbers (en-US digits for an English mail)."""
  formatted = intl_decimal(amount, locale="en-US" if lang == "en" else "sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)
  return f"{formatted} {js_str(currency)}"


@dataclass(frozen=True, slots=True)
class InvoiceEmailOverrides:
  """This send's own subject and message (SendInvoiceSchema email_subject / email_body): they win over the company
  texts and apply to every document type. Same placeholders; empty or whitespace-only = none."""

  subject: str | None = None
  body: str | None = None


@dataclass(frozen=True, slots=True)
class InvoiceEmailData:
  invoice: Row
  customer: Row
  company: Row
  # The Reply-To the message is sent with. Without one the "Svara direkt på detta mejl" line is left out: a reply
  # would land in the platform noreply sender.
  reply_to: str | None = None
  overrides: InvoiceEmailOverrides | None = None
  # Set when this email sends an already emailed invoice again (crm#1339). The subject is marked as a copy and the
  # message opens by saying when the original went out, so the customer does not book or pay it twice.
  copy_of: "InvoiceEmailCopyOf | None" = None


@dataclass(frozen=True, slots=True)
class InvoiceEmailCopyOf:
  # The original delivery's timestamp (an ISO instant or a datetime).
  sent_at: str | datetime | None


def _copy_notice_for(data: InvoiceEmailData, lang: EmailLang) -> str | None:
  """The copy notice of a resend, or None for an ordinary send."""
  if data.copy_of is None:
    return None
  sent_at = data.copy_of.sent_at
  sent_on = None
  if sent_at:
    instant = sent_at if isinstance(sent_at, datetime) else datetime.fromisoformat(sent_at.replace("Z", "+00:00"))
    sent_on = today_iso_stockholm(instant)
  number = data.invoice.get("invoice_number")
  return LABELS[lang].copy_notice(_get_document_label(data.invoice, lang), number if number is not None else "", sent_on)


def _build_placeholder_values(data: InvoiceEmailData, lang: EmailLang) -> dict[str, str]:
  invoice, customer, company = data.invoice, data.customer, data.company
  full_name = js_trim(customer.get("name") or "")
  return {
    "fakturanummer": invoice.get("invoice_number") if invoice.get("invoice_number") is not None else "",
    "kundnamn": full_name,
    "förnamn": invoicing.customer_greeting_name(customer),
    "företag": get_company_display_name(company),
    "förfallodatum": format_date(invoice.get("due_date")),
    "belopp": format_currency_for_customer(invoicing.get_amount_to_pay(invoice, company).to_pay, invoice.get("currency"), lang),
  }


@dataclass(frozen=True, slots=True)
class _ResolvedCustomTexts:
  subject: str | None
  greeting: str | None
  body: str | None
  signoff: str | None


def _company_texts(data: InvoiceEmailData, lang: EmailLang) -> Mapping[str, Any]:
  texts = data.company.get("invoice_email_texts") if _is_standard_invoice(data.invoice) else None
  lang_texts = texts.get(lang) if isinstance(texts, Mapping) else None
  return lang_texts if isinstance(lang_texts, Mapping) else {}


def _resolve_custom_texts(data: InvoiceEmailData, lang: EmailLang) -> _ResolvedCustomTexts:
  """The custom texts for one language: this send's own subject and body first, then the company's texts.

  Per-field fallback: missing / non-string / whitespace-only values are None and the caller uses the stock text.
  Returns RAW substituted strings: escaping is the caller's job per output variant (HTML vs text vs subject). The
  type checks are defensive: rows can be written outside the request schemas (scripts, SQL).
  """
  values = _build_placeholder_values(data, lang)

  def pick(v: Any) -> str | None:
    return apply_placeholders(js_trim(v), values) if isinstance(v, str) and js_trim(v) != "" else None

  company_texts = _company_texts(data, lang)
  overrides = data.overrides or InvoiceEmailOverrides()
  subject = pick(overrides.subject)
  body = pick(overrides.body)
  return _ResolvedCustomTexts(
    subject=subject if subject is not None else pick(company_texts.get("subject")),
    greeting=pick(company_texts.get("greeting")),
    body=body if body is not None else pick(company_texts.get("body")),
    signoff=pick(company_texts.get("signoff")),
  )


@dataclass(frozen=True, slots=True)
class EditableTexts:
  subject: str
  body: str


def invoice_email_editable_texts(data: InvoiceEmailData) -> EditableTexts:
  """The subject and message this email would use, as text a person edits: this send's own text, else the company's
  text (a standard faktura only), else the stock text, with the placeholders ({fakturanummer}, {belopp}, ...) left
  in. The invoice editor's "Redigera text för den här fakturan" starts from these, so an edited subject still gets
  the number the send allocates, not the number the preview predicted."""
  invoice, customer = data.invoice, data.customer
  lang = _resolve_lang(customer)
  labels = LABELS[lang]

  def raw(v: Any) -> str | None:
    return js_trim(v) if isinstance(v, str) and js_trim(v) != "" else None

  company_texts = _company_texts(data, lang)
  overrides = data.overrides or InvoiceEmailOverrides()
  doc_type = _doc_type(invoice)
  if invoice.get("credited_invoice_id"):
    stock_body = labels.body_credit_note
  elif doc_type == "quote":
    stock_body = labels.body_quote(_quote_valid_until(invoice))
  else:
    stock_body = labels.body_invoice
  subject = raw(overrides.subject)
  if subject is None:
    subject = raw(company_texts.get("subject"))
  if subject is None:
    subject = labels.subject_from(_get_document_label(invoice, lang), "{fakturanummer}", "{företag}")
  body = raw(overrides.body)
  if body is None:
    body = raw(company_texts.get("body"))
  if body is None:
    body = stock_body
  return EditableTexts(subject=subject, body=body)


_HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")


def _safe_branding_color(value: str | None, fallback: str) -> str:
  """Minimal hex validator: guards against branding values that bypass the settings UI and could inject CSS via
  crafted strings. Anything malformed falls back to the legacy default."""
  if not value:
    return fallback
  return value if _HEX_COLOR.fullmatch(value) else fallback


@dataclass(frozen=True, slots=True)
class InvoiceEmailPaymentRow:
  label: str
  value: str
  emphasis: bool | None = None


def invoice_email_payment_rows(company: Row, invoice: Row, lang: EmailLang) -> list[InvoiceEmailPaymentRow]:
  """The payment rows of the invoice email and the reminder email: the PDF payment box's rows (same order, budget
  and labels), so the customer never sees one instruction in the email and another on the faktura. The last row is
  the reference the customer copies into the bank: the OCR reference exactly when the PDF prints one, else the
  invoice number as a plain message. The payment link is left out: the invoice email shows it as its own "Betala
  online" button and line."""
  return [
    InvoiceEmailPaymentRow(label=row.label, value=row.value, emphasis=True) if row.emphasis else InvoiceEmailPaymentRow(label=row.label, value=row.value)
    for row in invoicing.build_invoice_payment_rows(company=company, invoice=invoice, lang=lang)
    if row.key != "payment_link"
  ]


def payment_rows_html(rows: list[InvoiceEmailPaymentRow], indent: str) -> str:
  return "".join(
    f"""
{indent}<tr>
{indent}  <td style="padding: 6px 0; color: #666; font-size: 14px; width: 140px;">{row.label}</td>
{indent}  <td style="padding: 6px 0;{" font-weight: 500;" if row.emphasis else ""}">{escape_html(row.value)}</td>
{indent}</tr>
{indent}"""
    for row in rows
  )


@dataclass(frozen=True, slots=True)
class _DocumentKind:
  is_credit_note: bool
  is_quote: bool
  hide_payment: bool


def _document_kind(invoice: Row) -> _DocumentKind:
  is_credit_note = bool(invoice.get("credited_invoice_id"))
  doc_type = _doc_type(invoice)
  # A quote (offert) is never a payment request: no payment details, no pay-online button; its expiry replaces the
  # due date.
  is_quote = doc_type == "quote"
  hide_payment = is_credit_note or doc_type == "delivery_note" or doc_type == "proforma" or is_quote
  return _DocumentKind(is_credit_note=is_credit_note, is_quote=is_quote, hide_payment=hide_payment)


def _autogiro_notice(invoice: Row, lang: EmailLang, hide_payment: bool) -> Mapping[str, str] | None:
  """The Autogiro heading and sentence for an invoice Bankgirot debits, as the PDF prints them, or None when the
  customer pays it (or the document asks for no payment). It replaces the payment heading and the pay-online link:
  the email never also asks the customer to pay by hand."""
  if hide_payment or not invoice_autogiro_payer_number(invoice):
    return None
  return INVOICE_AUTOGIRO_TEXT[lang]


def _stock_body(invoice: Row, labels: _Labels, kind: _DocumentKind) -> str:
  if kind.is_credit_note:
    return labels.body_credit_note
  if kind.is_quote:
    return labels.body_quote(_quote_valid_until(invoice))
  return labels.body_invoice


def generate_invoice_email_html(data: InvoiceEmailData) -> str:
  invoice, customer = data.invoice, data.customer
  company = invoicing.company_with_invoice_payment_account(data.company, invoice.get("currency"), invoice.get("payment_details"))

  lang = _resolve_lang(customer)
  labels = LABELS[lang]
  document_type = _get_document_label(invoice, lang)
  kind = _document_kind(invoice)
  autogiro = _autogiro_notice(invoice, lang, kind.hide_payment)
  first_name = invoicing.customer_greeting_name(customer)
  custom = _resolve_custom_texts(data, lang)
  copy_notice = _copy_notice_for(data, lang)
  stock_body = _stock_body(invoice, labels, kind)

  # Primary color drives the heading accent and the highlighted total, sanitized to a strict hex pattern. Credit
  # notes use the success green for the total regardless of branding ("money coming back = green").
  primary_color = _safe_branding_color(company.get("invoice_primary_color"), "#111111")
  number = js_str(invoice.get("invoice_number"))
  display_name = get_company_display_name(company)

  greeting = user_text_to_html(custom.greeting) if custom.greeting is not None else escape_html(labels.greeting(first_name))
  body = user_text_to_html(custom.body) if custom.body is not None else stock_body
  due_label = labels.valid_until if kind.is_quote else labels.due_date
  due_color = "#333" if kind.is_credit_note or kind.is_quote else "#e11d48"
  due_value = _quote_valid_until(invoice) if kind.is_quote else format_date(invoice.get("due_date"))
  total_label = labels.total_quote if kind.is_quote else labels.to_pay
  total_color = "#059669" if kind.is_credit_note else primary_color
  total = format_currency_for_customer(invoicing.get_amount_to_pay(invoice, company).to_pay, invoice.get("currency"), lang)

  pay_online = (
    f"""
    <div style="margin-bottom: 30px; text-align: center;">
      <a href="{escape_html(invoice["payment_link_url"])}" style="display: inline-block; background: {primary_color}; color: #ffffff; text-decoration: none; padding: 12px 32px; border-radius: 6px; font-size: 16px; font-weight: 600;">
        {labels.pay_online}
      </a>
    </div>
    """  # noqa: E501
    if not kind.hide_payment and not autogiro and invoice.get("payment_link_url")
    else ""
  )

  autogiro_line = (
    f"""
      <p style="margin: 0 0 10px 0;">{escape_html(autogiro["notice"])}</p>"""
    if autogiro
    else ""
  )
  payment_details = (
    f"""
    <div style="margin-bottom: 30px;">
      <h2 style="margin: 0 0 15px 0; font-size: 16px; font-weight: 600; color: {primary_color};">
        {autogiro["heading"] if autogiro else labels.payment_heading}
      </h2>{autogiro_line}
      <table style="width: 100%; border-collapse: collapse;">
        {payment_rows_html(invoice_email_payment_rows(company, invoice, lang), "        ")}
      </table>
    </div>
    """
    if not kind.hide_payment
    else ""
  )

  questions = (
    f"""
      <p style="margin: 0 0 10px 0; color: #666; font-size: 14px;">
        {labels.questions_quote if kind.is_quote else labels.questions}
      </p>
      """
    if data.reply_to
    else ""
  )

  org_line = (
    f"""
      <p style="margin: 10px 0 0 0; color: #999; font-size: 12px;">
        {labels.org_no} {js_str(company.get("org_number"))}{_registered_office_html(company, labels)}
        {f" | {labels.vat} {js_str(company.get('vat_number'))}" if company.get("vat_number") else ""}
        {f" | {labels.f_skatt}" if company.get("f_skatt") else ""}
      </p>
      """
    if company.get("org_number")
    else ""
  )

  signoff = user_text_to_html(custom.signoff) if custom.signoff is not None else labels.sincerely
  copy_notice_html = (
    f"""
      <p style="margin: 0 0 15px 0;">{escape_html(copy_notice)}</p>"""
    if copy_notice
    else ""
  )

  return f"""
<!DOCTYPE html>
<html lang="{labels.html_lang}">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{document_type} {number}</title>
</head>
<body style="margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333;">
  <div style="max-width: 600px; margin: 0 auto; padding: 40px 20px;">
    <!-- Header -->
    <div style="margin-bottom: 30px; border-bottom: 2px solid {primary_color}; padding-bottom: 16px;">
      <h1 style="margin: 0 0 10px 0; font-size: 24px; font-weight: 600; color: {primary_color};">
        {labels.document_from(document_type, display_name)}
      </h1>
      <p style="margin: 0; color: #666; font-size: 14px;">
        {labels.document_number(document_type)} {number}
      </p>
    </div>

    <!-- Greeting -->
    <div style="margin-bottom: 30px;">
      <p style="margin: 0 0 15px 0;">
        {greeting}
      </p>{copy_notice_html}
      <p style="margin: 0;">
        {body}
      </p>
    </div>

    <!-- Summary Box -->
    <div style="background: #f8f9fa; border-radius: 8px; padding: 25px; margin-bottom: 30px;">
      <table style="width: 100%; border-collapse: collapse;">
        <tr>
          <td style="padding: 8px 0; color: #666; font-size: 14px;">{labels.document_number(document_type)}</td>
          <td style="padding: 8px 0; text-align: right; font-weight: 500;">{number}</td>
        </tr>
        <tr>
          <td style="padding: 8px 0; color: #666; font-size: 14px;">{labels.document_date(document_type)}</td>
          <td style="padding: 8px 0; text-align: right;">{format_date(invoice.get("invoice_date"))}</td>
        </tr>
        <tr>
          <td style="padding: 8px 0; color: #666; font-size: 14px;">{due_label}</td>
          <td style="padding: 8px 0; text-align: right; font-weight: 500; color: {due_color};">
            {due_value}
          </td>
        </tr>
        <tr>
          <td colspan="2" style="padding: 15px 0 8px 0; border-top: 1px solid #e5e7eb;"></td>
        </tr>
        <tr>
          <td style="padding: 8px 0; font-size: 18px; font-weight: 600;">{total_label}</td>
          <td style="padding: 8px 0; text-align: right; font-size: 18px; font-weight: 600; color: {total_color};">
            {total}
          </td>
        </tr>
      </table>
    </div>

    <!-- Pay-online button: only when the user pasted a payment link on this
         invoice. The URL is schema-validated (https-only) but still escaped
         for the attribute context: a URL may legally contain quotes. -->
    {pay_online}

    <!-- Payment Details: mirrors the PDF payment box row for row. -->
    {payment_details}

    <!-- Footer -->
    <div style="margin-top: 30px; padding-top: 20px; border-top: 1px solid #e5e7eb;">
      {questions}
      <p style="margin: 0; color: #666; font-size: 14px;">
        {signoff}<br>
        <strong style="color: {primary_color};">{display_name}</strong>
      </p>
      {org_line}
    </div>
  </div>
</body>
</html>
"""  # noqa: E501


def generate_invoice_email_text(data: InvoiceEmailData) -> str:
  invoice, customer = data.invoice, data.customer
  company = invoicing.company_with_invoice_payment_account(data.company, invoice.get("currency"), invoice.get("payment_details"))

  lang = _resolve_lang(customer)
  labels = LABELS[lang]
  document_type = _get_document_label(invoice, lang)
  kind = _document_kind(invoice)
  autogiro = _autogiro_notice(invoice, lang, kind.hide_payment)
  first_name = invoicing.customer_greeting_name(customer)
  custom = _resolve_custom_texts(data, lang)
  copy_notice = _copy_notice_for(data, lang)
  stock_body = _stock_body(invoice, labels, kind)
  number = js_str(invoice.get("invoice_number"))
  display_name = get_company_display_name(company)

  text = f"{labels.document_from(document_type, display_name)}\n"
  text += f"{labels.document_number(document_type)} {number}\n\n"

  text += f"{custom.greeting if custom.greeting is not None else labels.greeting(first_name)}\n\n"

  if copy_notice:
    text += f"{copy_notice}\n\n"

  text += f"{custom.body if custom.body is not None else stock_body}\n\n"

  text += f"{labels.document_summary(document_type)}\n"
  text += "---\n"
  text += f"{labels.document_number(document_type)} {number}\n"
  text += f"{labels.document_date(document_type)} {format_date(invoice.get('invoice_date'))}\n"
  text += f"{labels.valid_until} {_quote_valid_until(invoice)}\n" if kind.is_quote else f"{labels.due_date} {format_date(invoice.get('due_date'))}\n"
  total = format_currency_for_customer(invoicing.get_amount_to_pay(invoice, company).to_pay, invoice.get("currency"), lang)
  text += f"{labels.total_quote if kind.is_quote else labels.to_pay} {total}\n"
  text += "---\n\n"

  if not kind.hide_payment:
    text += f"{autogiro['heading'] if autogiro else labels.payment_heading}:\n"
    if autogiro:
      text += f"{autogiro['notice']}\n"
    elif invoice.get("payment_link_url"):
      text += f"{labels.pay_online}: {invoice['payment_link_url']}\n"
    for row in invoice_email_payment_rows(company, invoice, lang):
      text += f"{row.label} {row.value}\n"
    text += "\n"

  if data.reply_to:
    text += f"{labels.questions_quote if kind.is_quote else labels.questions}\n\n"
  text += f"{custom.signoff if custom.signoff is not None else labels.sincerely}\n"
  text += f"{display_name}\n"

  if company.get("org_number"):
    text += f"\n{labels.org_no} {js_str(company['org_number'])}"
    office = seller_registered_office(company)
    if office:
      text += f" | {labels.registered_office} {office}"
    if company.get("vat_number"):
      text += f" | {labels.vat} {js_str(company['vat_number'])}"
    if company.get("f_skatt"):
      text += f" | {labels.f_skatt}"
    text += "\n"

  return text


def generate_invoice_email_subject(data: InvoiceEmailData) -> str:
  invoice, customer, company = data.invoice, data.customer, data.company
  lang = _resolve_lang(customer)
  labels = LABELS[lang]

  # A resend keeps the subject the invoice is sent with and marks it a copy.
  prefix = labels.copy_subject_prefix if data.copy_of is not None else ""

  # Sanitization runs after substitution, so a pathological placeholder value containing a newline is also
  # flattened to a single header line.
  custom = _resolve_custom_texts(data, lang)
  if custom.subject is not None:
    return sanitize_subject_line(f"{prefix}{custom.subject}")

  document_type = _get_document_label(invoice, lang)
  number = invoice.get("invoice_number")
  return f"{prefix}{labels.subject_from(document_type, number if number is not None else '', get_company_display_name(company))}"


# ── Payment confirmation (#1693) ─────────────────────────────────────────────────────────────────────────────
#
# Sent on request for a paid faktura, with the BETALD re-render attached. It is not an invoice send: no custom
# invoice texts apply, no payment details are listed (nothing is due), and nothing here touches delivery history.


def _paid_amount_for_customer(invoice: Row, company: Row) -> Any:
  # What the customer actually paid; the deduction-aware amount to pay is only the fallback for legacy rows marked
  # paid before paid_amount was recorded.
  paid = invoice.get("paid_amount")
  return paid if paid is not None else invoicing.get_amount_to_pay(invoice, company).to_pay


def _paid_date_for_customer(invoice: Row) -> str | None:
  return format_date(invoice["paid_at"]) if invoice.get("paid_at") else None


def _number_or_empty(invoice: Row) -> str:
  number = invoice.get("invoice_number")
  return number if number is not None else ""


def generate_payment_confirmation_email_subject(data: InvoiceEmailData) -> str:
  labels = LABELS[_resolve_lang(data.customer)]
  return sanitize_subject_line(labels.confirmation_subject(_number_or_empty(data.invoice), get_company_display_name(data.company)))


def generate_payment_confirmation_email_html(data: InvoiceEmailData) -> str:
  invoice, customer, company = data.invoice, data.customer, data.company
  lang = _resolve_lang(customer)
  labels = LABELS[lang]
  first_name = invoicing.customer_greeting_name(customer)
  primary_color = _safe_branding_color(company.get("invoice_primary_color"), "#111111")
  paid_date = _paid_date_for_customer(invoice)
  paid_amount = format_currency_for_customer(_paid_amount_for_customer(invoice, company), invoice.get("currency"), lang)
  invoice_number = escape_html(_number_or_empty(invoice))
  display_name = get_company_display_name(company)

  paid_row = (
    f"""
        <tr>
          <td style="padding: 8px 0; color: #666; font-size: 14px;">{labels.confirmation_paid_on}</td>
          <td style="padding: 8px 0; text-align: right;">{paid_date}</td>
        </tr>
        """
    if paid_date
    else ""
  )
  questions = f'<p style="margin: 0 0 10px 0; color: #666; font-size: 14px;">{labels.confirmation_questions}</p>' if data.reply_to else ""
  org_line = (
    f"""
      <p style="margin: 10px 0 0 0; color: #999; font-size: 12px;">
        {labels.org_no} {escape_html(company["org_number"])}{_registered_office_html(company, labels)}
        {f" | {labels.vat} {escape_html(company['vat_number'])}" if company.get("vat_number") else ""}
        {f" | {labels.f_skatt}" if company.get("f_skatt") else ""}
      </p>
      """
    if company.get("org_number")
    else ""
  )

  return f"""
<!DOCTYPE html>
<html lang="{labels.html_lang}">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escape_html(labels.confirmation_subject(_number_or_empty(invoice), display_name))}</title>
</head>
<body style="margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333;">
  <div style="max-width: 600px; margin: 0 auto; padding: 40px 20px;">
    <div style="margin-bottom: 30px; border-bottom: 2px solid {primary_color}; padding-bottom: 16px;">
      <h1 style="margin: 0 0 10px 0; font-size: 24px; font-weight: 600; color: {primary_color};">
        {escape_html(labels.confirmation_heading(display_name))}
      </h1>
      <p style="margin: 0; color: #666; font-size: 14px;">
        {labels.document_number(labels.doc_invoice)} {invoice_number}
      </p>
    </div>

    <div style="margin-bottom: 30px;">
      <p style="margin: 0 0 15px 0;">{escape_html(labels.greeting(first_name))}</p>
      <p style="margin: 0;">{escape_html(labels.confirmation_body(_number_or_empty(invoice)))}</p>
    </div>

    <div style="background: #f8f9fa; border-radius: 8px; padding: 25px; margin-bottom: 30px;">
      <table style="width: 100%; border-collapse: collapse;">
        <tr>
          <td style="padding: 8px 0; color: #666; font-size: 14px;">{labels.document_number(labels.doc_invoice)}</td>
          <td style="padding: 8px 0; text-align: right; font-weight: 500;">{invoice_number}</td>
        </tr>
        <tr>
          <td style="padding: 8px 0; color: #666; font-size: 14px;">{labels.document_date(labels.doc_invoice)}</td>
          <td style="padding: 8px 0; text-align: right;">{format_date(invoice.get("invoice_date"))}</td>
        </tr>
        {paid_row}
        <tr>
          <td colspan="2" style="padding: 15px 0 8px 0; border-top: 1px solid #e5e7eb;"></td>
        </tr>
        <tr>
          <td style="padding: 8px 0; font-size: 18px; font-weight: 600;">{labels.confirmation_paid_amount}</td>
          <td style="padding: 8px 0; text-align: right; font-size: 18px; font-weight: 600; color: #059669;">
            {paid_amount}
          </td>
        </tr>
      </table>
    </div>

    <div style="margin-top: 30px; padding-top: 20px; border-top: 1px solid #e5e7eb;">
      {questions}
      <p style="margin: 0; color: #666; font-size: 14px;">
        {labels.sincerely}<br>
        <strong style="color: {primary_color};">{escape_html(display_name)}</strong>
      </p>
      {org_line}
    </div>
  </div>
</body>
</html>
"""  # noqa: E501


def generate_payment_confirmation_email_text(data: InvoiceEmailData) -> str:
  invoice, customer, company = data.invoice, data.customer, data.company
  lang = _resolve_lang(customer)
  labels = LABELS[lang]
  first_name = invoicing.customer_greeting_name(customer)
  paid_date = _paid_date_for_customer(invoice)
  number = _number_or_empty(invoice)
  display_name = get_company_display_name(company)

  text = f"{labels.confirmation_heading(display_name)}\n"
  text += f"{labels.document_number(labels.doc_invoice)} {number}\n\n"
  text += f"{labels.greeting(first_name)}\n\n"
  text += f"{labels.confirmation_body(number)}\n\n"
  text += "---\n"
  text += f"{labels.document_number(labels.doc_invoice)} {number}\n"
  text += f"{labels.document_date(labels.doc_invoice)} {format_date(invoice.get('invoice_date'))}\n"
  if paid_date:
    text += f"{labels.confirmation_paid_on} {paid_date}\n"
  text += f"{labels.confirmation_paid_amount} {format_currency_for_customer(_paid_amount_for_customer(invoice, company), invoice.get('currency'), lang)}\n"
  text += "---\n\n"
  if data.reply_to:
    text += f"{labels.confirmation_questions}\n\n"
  text += f"{labels.sincerely}\n"
  text += f"{display_name}\n"

  if company.get("org_number"):
    text += f"\n{labels.org_no} {js_str(company['org_number'])}"
    office = seller_registered_office(company)
    if office:
      text += f" | {labels.registered_office} {office}"
    if company.get("vat_number"):
      text += f" | {labels.vat} {js_str(company['vat_number'])}"
    if company.get("f_skatt"):
      text += f" | {labels.f_skatt}"
    text += "\n"

  return text
