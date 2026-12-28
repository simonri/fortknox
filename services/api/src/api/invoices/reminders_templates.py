"""The reminder email, per level, in the customer's language (src/lib/reminders/templates.ts; customers.language, Swedish
unless 'en'). It shows what is left to pay, not the original total, and the payment rows of the invoice email and the PDF, so
the customer sees one way to pay everywhere. The invoice's payment link is the invoice email's "Betala online" button, until a
payment comes in: the link may ask for a fixed amount, which is too much after a part payment.

The final reminder carries its pay-by date as a row of its own, so a company text that leaves out {betala_senast} still says
by when. No fee and no interest: nothing here adds to what is owed. Level 3 is a final reminder, not an inkassovarning: a
company reminding by mail without a collections connection has no inkasso to hand the claim to.

A company's own texts (company_settings.reminder_text_overrides) replace the Swedish stock texts per level and field; they go
through the same placeholder pass and escaping. English mail keeps the stock English texts, since the company's texts are
written in Swedish."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.common.format import format_date, get_company_display_name
from api.common.zod import js_trim
from api.invoices.email_recipients import customer_greeting_name
from api.invoices.payment_accounts import company_with_invoice_payment_account
from api.invoices.payment_rows import invoice_autogiro_payer_number
from api.invoices.reminders_policy import ReminderLevel
from api.invoices.rounding import get_amount_to_pay
from api.invoices.seller_registered_office import seller_registered_office
from api.mailer.invoice_templates import EmailLang, InvoiceEmailPaymentRow, format_currency_for_customer, invoice_email_payment_rows
from api.mailer.user_text import apply_placeholders, escape_html, sanitize_subject_line, user_text_to_html
from api.money import round_ore, to_double

FINAL_REMINDER_PAY_WITHIN_DAYS = 8
"""The final reminder asks for payment within this many days of its send date, shown as a date."""


@dataclass(frozen=True, slots=True)
class ReminderText:
  subject: str
  body: str


REMINDER_EMAIL_DEFAULT_TEXTS: Mapping[EmailLang, Mapping[ReminderLevel, ReminderText]] = {
  "sv": {
    1: ReminderText(
      subject="Vänlig påminnelse: Faktura {fakturanummer} - {belopp}",
      body="Vi vill påminna dig om att faktura {fakturanummer} förföll till betalning den {förfallodatum}. "
      + "Om du redan har betalat kan du bortse från den här påminnelsen.",
    ),
    2: ReminderText(
      subject="Andra påminnelsen: Faktura {fakturanummer} - {belopp}",
      body="Trots vår tidigare påminnelse har vi ännu inte fått betalt för faktura {fakturanummer}, "
      + "som förföll den {förfallodatum}. Vi ber dig betala det som återstår så snart som möjligt.",
    ),
    3: ReminderText(
      subject="Slutlig påminnelse: Faktura {fakturanummer} - {belopp}",
      body="Det här är en slutlig påminnelse om faktura {fakturanummer}, som förföll den {förfallodatum}. "
      + "Vi har trots tidigare påminnelser inte fått din betalning och ber dig betala senast den {betala_senast}.",
    ),
  },
  "en": {
    1: ReminderText(
      subject="Friendly reminder: Invoice {fakturanummer} - {belopp}",
      body="This is a reminder that invoice {fakturanummer} was due for payment on {förfallodatum}. If you have already paid, please disregard this reminder.",
    ),
    2: ReminderText(
      subject="Second reminder: Invoice {fakturanummer} - {belopp}",
      body="Despite our earlier reminder we have not yet received payment for invoice {fakturanummer}, "
      + "which was due on {förfallodatum}. Please pay the remaining amount as soon as possible.",
    ),
    3: ReminderText(
      subject="Final reminder: Invoice {fakturanummer} - {belopp}",
      body="This is a final reminder about invoice {fakturanummer}, which was due on {förfallodatum}. "
      + "Despite earlier reminders we have not received your payment, and we ask you to pay by {betala_senast}.",
    ),
  },
}


@dataclass(frozen=True, slots=True)
class _Words:
  heading: Mapping[ReminderLevel, str]
  from_company: str
  hello: str
  invoice_number: str
  invoice_date: str
  due_date: str
  pay_by: str
  invoice_amount: str
  # A ROT/RUT invoice prints a larger total, then the deduction: this is the customer's share.
  invoice_amount_after_deduction: str
  paid: str
  remaining: str
  pay_online: str
  payment_heading: str
  action_lead: str
  action_link: str
  questions: str
  sincerely: str
  org_no: str
  registered_office: str
  vat: str = "VAT:"


_WORDS: Mapping[EmailLang, _Words] = {
  "sv": _Words(
    heading={1: "Vänlig påminnelse", 2: "Andra påminnelsen", 3: "Slutlig påminnelse"},
    from_company="från",
    hello="Hej",
    invoice_number="Fakturanummer:",
    invoice_date="Fakturadatum:",
    due_date="Förfallodatum:",
    pay_by="Betala senast:",
    invoice_amount="Fakturabelopp:",
    invoice_amount_after_deduction="Ditt belopp enligt fakturan:",
    paid="Betalt:",
    remaining="Att betala:",
    pay_online="Betala online",
    payment_heading="Betalningsinformation",
    action_lead="Har du redan betalat, eller stämmer något inte med fakturan?",
    action_link="Meddela oss här",
    questions="Har du frågor? Svara direkt på det här mejlet.",
    sincerely="Med vänliga hälsningar,",
    org_no="Org.nr:",
    registered_office="Säte:",
  ),
  "en": _Words(
    heading={1: "Friendly reminder", 2: "Second reminder", 3: "Final reminder"},
    from_company="from",
    hello="Hi",
    invoice_number="Invoice number:",
    invoice_date="Invoice date:",
    due_date="Due date:",
    pay_by="Pay by:",
    invoice_amount="Invoice amount:",
    invoice_amount_after_deduction="Your amount on the invoice:",
    paid="Paid:",
    remaining="Amount due:",
    pay_online="Pay online",
    payment_heading="Payment information",
    action_lead="Already paid, or is something wrong with the invoice?",
    action_link="Let us know here",
    questions="Questions? Reply directly to this email.",
    sincerely="Kind regards,",
    org_no="Reg. no.:",
    registered_office="Registered office:",
  ),
}

# Statutory Swedish phrase, kept verbatim in both languages (as on the invoice email).
_F_SKATT = "Innehar F-skattsedel"


@dataclass(frozen=True, slots=True)
class RenderedReminderEmail:
  subject: str
  html: str
  text: str


def _company_text(company: Mapping[str, Any], level: ReminderLevel, field: str, lang: EmailLang) -> str | None:
  """The company's text for this level and field, Swedish mail only; None means the stock text."""
  if lang != "sv":
    return None
  overrides = company.get("reminder_text_overrides")
  level_texts = overrides.get(f"level_{level}") if isinstance(overrides, Mapping) else None
  value = level_texts.get(field) if isinstance(level_texts, Mapping) else None
  return (js_trim(value) or None) if isinstance(value, str) else None


def _brand_color(value: str | None) -> str:
  return value if value and re.fullmatch(r"#[0-9A-Fa-f]{6}", value) else "#111111"


@dataclass(frozen=True, slots=True)
class _Parts:
  level: ReminderLevel
  lang: EmailLang
  greeting: str
  color: str
  body: str
  summary: Sequence[tuple[str, str]]
  amount: str
  payment: Sequence[InvoiceEmailPaymentRow]
  # The invoice's own payment link; None leaves the button out.
  pay_link: str | None
  action_url: str | None
  reply_to: str | None
  footer: str | None
  company_name: str

  @property
  def heading(self) -> str:
    words = _WORDS[self.lang]
    return f"{words.heading[self.level]} {words.from_company} {self.company_name}"


def _footer(company: Mapping[str, Any], words: _Words) -> str | None:
  if not company.get("org_number"):
    return None
  # A reminder is a letter from the company: an aktiebolag's letters state its säte next to the org.nr (ABL 28 kap. 5 §), as
  # the invoice e-mail does.
  office = seller_registered_office(company)
  parts = [f"{words.org_no} {company['org_number']}"]
  if office:
    parts.append(f"{words.registered_office} {office}")
  if company.get("vat_number"):
    parts.append(f"{words.vat} {company['vat_number']}")
  if company.get("f_skatt"):
    parts.append(_F_SKATT)
  return " | ".join(parts)


def render_reminder_email(
  *,
  level: ReminderLevel,
  invoice: Mapping[str, Any],
  customer: Mapping[str, Any],
  company: Mapping[str, Any],
  amount: Decimal,
  remaining: Decimal,
  pay_by: str,
  overdue_days: int | float,
  action_url: str | None,
  reply_to: str | None = None,
) -> RenderedReminderEmail:
  """`amount` is what the invoice asked for and `remaining` what is left of it (collection_claim), in the invoice currency;
  `pay_by` the date the final reminder asks payment by (ISO); `overdue_days` whole days past the due date today; `action_url`
  the customer's page to answer "already paid" or "disputed" (None leaves the line out); `reply_to` the Reply-To the mail goes
  with (without one the "reply to this mail" line is left out)."""
  payee = company_with_invoice_payment_account(company, invoice["currency"], invoice.get("payment_details"))
  lang: EmailLang = "en" if customer.get("language") == "en" else "sv"
  words, stock = _WORDS[lang], REMINDER_EMAIL_DEFAULT_TEXTS[lang][level]
  company_name = get_company_display_name(payee)
  number = "" if invoice.get("invoice_number") is None else invoice["invoice_number"]
  first_name = customer_greeting_name(customer)

  def money(value: Decimal) -> str:
    return format_currency_for_customer(value, invoice["currency"], lang)

  values = {
    "fakturanummer": number,
    "kundnamn": js_trim(customer.get("name") or ""),
    "förnamn": first_name,
    "företag": company_name,
    "fakturadatum": format_date(invoice["invoice_date"]),
    "förfallodatum": format_date(invoice["due_date"]),
    "belopp": money(remaining),
    "dagar": str(overdue_days),
    "betala_senast": format_date(pay_by),
  }
  subject = sanitize_subject_line(apply_placeholders(_company_text(company, level, "subject", lang) or stock.subject, values))

  summary = [(words.invoice_number, number), (words.invoice_date, values["fakturadatum"]), (words.due_date, values["förfallodatum"])]
  if level == 3:
    summary.append((words.pay_by, values["betala_senast"]))
  # A part payment shows what the invoice asked for and what came in, so the smaller amount asked for is not a surprise.
  paid = round_ore(to_double(amount) - to_double(remaining))
  if paid > 0:
    deduction = get_amount_to_pay(invoice, payee).deduction_applies
    summary += [(words.invoice_amount_after_deduction if deduction else words.invoice_amount, money(amount)), (words.paid, money(paid))]
  # As on the invoice email; never on an Autogiro invoice, which Bankgirot debits.
  link = js_trim(invoice.get("payment_link_url") or "") if paid <= 0 and not invoice_autogiro_payer_number(invoice) else ""

  parts = _Parts(
    level=level,
    lang=lang,
    greeting=f"{words.hello}{f' {first_name}' if first_name else ''},",
    color=_brand_color(company.get("invoice_primary_color")),
    body=apply_placeholders(_company_text(company, level, "body", lang) or stock.body, values),
    summary=summary,
    amount=values["belopp"],
    payment=invoice_email_payment_rows(payee, invoice, lang),
    pay_link=link or None,
    action_url=action_url or None,
    reply_to=reply_to or None,
    footer=_footer(payee, words),
    company_name=company_name,
  )
  return RenderedReminderEmail(subject=subject, html=_html(parts), text=_text(parts))


_MUTED = "color: #666; font-size: 14px;"


def _cell_row(label: str, value: str, value_style: str = "") -> str:
  return (
    f'<tr><td style="padding: 6px 0; {_MUTED}">{escape_html(label)}</td>'
    + f'<td style="padding: 6px 0; text-align: right;{value_style}">{escape_html(value)}</td></tr>'
  )


def _html(p: _Parts) -> str:
  words, color, heading = _WORDS[p.lang], p.color, escape_html(p.heading)
  payment_rows = "".join(_cell_row(row.label, row.value, " font-weight: 500;" if row.emphasis else "") for row in p.payment)
  # The invoice email's pay-online button. The URL is schema-validated (https-only) but still escaped for the attribute.
  pay_online = (
    f'<div style="margin-bottom: 25px; text-align: center;"><a href="{escape_html(p.pay_link)}" style="display: inline-block; '
    + f"background: {color}; color: #ffffff; text-decoration: none; padding: 12px 32px; border-radius: 6px; font-size: 16px; "
    + f'font-weight: 600;">{escape_html(words.pay_online)}</a></div>'
    if p.pay_link
    else ""
  )
  action = (
    f'<p style="margin: 0 0 20px 0;">{escape_html(words.action_lead)} <a href="{escape_html(p.action_url)}" style="color: {color};">'
    + f"{escape_html(words.action_link)}</a></p>"
    if p.action_url
    else ""
  )
  questions = f'<p style="margin: 0 0 10px 0; {_MUTED}">{escape_html(words.questions)}</p>' if p.reply_to else ""
  legal = f'<p style="margin: 10px 0 0 0; color: #999; font-size: 12px;">{escape_html(p.footer)}</p>' if p.footer else ""
  return "\n".join(
    [
      "<!DOCTYPE html>",
      f'<html lang="{p.lang}">',
      f'<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>{heading}</title></head>',
      (
        "<body style=\"margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; "
        + 'line-height: 1.6; color: #333;">'
      ),
      '<div style="max-width: 600px; margin: 0 auto; padding: 40px 20px;">',
      (
        f'<h1 style="margin: 0 0 24px 0; padding-bottom: 16px; border-bottom: 2px solid {color}; font-size: 22px; font-weight: 600; '
        + f'color: {color};">{heading}</h1>'
      ),
      f'<p style="margin: 0 0 15px 0;">{escape_html(p.greeting)}</p>',
      f'<p style="margin: 0 0 25px 0;">{user_text_to_html(p.body)}</p>',
      '<table style="width: 100%; border-collapse: collapse; background: #f8f9fa; border-radius: 8px; margin-bottom: 25px;">',
      "".join(_cell_row(label, value) for label, value in p.summary),
      _cell_row(words.remaining, p.amount, f" font-size: 18px; font-weight: 600; color: {color};"),
      "</table>",
      pay_online,
      f'<h2 style="margin: 0 0 10px 0; font-size: 16px; font-weight: 600; color: {color};">{escape_html(words.payment_heading)}</h2>',
      f'<table style="width: 100%; border-collapse: collapse; margin-bottom: 25px;">{payment_rows}</table>',
      action,
      '<div style="padding-top: 20px; border-top: 1px solid #e5e7eb;">',
      questions,
      f'<p style="margin: 0; {_MUTED}">{escape_html(words.sincerely)}<br><strong style="color: {color};">{escape_html(p.company_name)}</strong></p>',
      legal,
      "</div>",
      "</div>",
      "</body>",
      "</html>",
    ]
  )


def _text(p: _Parts) -> str:
  words = _WORDS[p.lang]
  lines = [p.heading, "", p.greeting, "", p.body, "", *(f"{label} {value}" for label, value in p.summary), f"{words.remaining} {p.amount}", ""]
  lines.append(f"{words.payment_heading}:")
  if p.pay_link:
    lines.append(f"{words.pay_online}: {p.pay_link}")
  lines += [*(f"{row.label} {row.value}" for row in p.payment), ""]
  if p.action_url:
    lines += [f"{words.action_lead} {words.action_link}: {p.action_url}", ""]
  if p.reply_to:
    lines += [words.questions, ""]
  lines += [words.sincerely, p.company_name]
  if p.footer:
    lines += ["", p.footer]
  return "\n".join(lines) + "\n"
