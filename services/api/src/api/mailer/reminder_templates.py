"""Amounts for invoice reminders; port of src/lib/email/reminder-templates.ts.

At the f55bc8614 pin the file holds only REMINDER_FEE_CURRENCY, ReminderAmounts and calculate_reminder_amounts: the
automatic reminder sender, its cron and its email templates were removed (Plan 2 step 18), and what stays is the
amount split the public reminder action page shows for reminders already sent. Everything else here is a bridge at
the previous pin for the reminder processor (api.invoices.reminder_processor) and the settings copies that still
import it; it goes when invoicing's delta deletes them (invoicing.delta.17, FOLLOWUPS platform.delta.04), and so does
its test file test_mail_reminder_templates_bridge.py.

Rows are mappings as in api.mailer.invoice_templates. Amounts are JS numbers in the TS: sums and the
`Math.round(x * 100) / 100` idiom are evaluated on doubles (api.money.js_round2) and returned as Decimal.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.common.format import format_currency, format_date, get_company_display_name, intl_decimal
from api.common.zod import js_trim
from api.invoices import service as invoicing
from api.mailer.invoice_templates import invoice_email_payment_rows, js_str, payment_rows_html
from api.mailer.user_text import apply_placeholders, escape_html, sanitize_subject_line
from api.money import js_round2, to_double

type Row = Mapping[str, Any]
type ReminderLevel = Literal[1, 2, 3]
type ReminderLevelKey = Literal["level_1", "level_2", "level_3"]


def reminder_principal(invoice: Row, company: Row) -> Any:
  """What the customer was asked to pay on the original invoice: the öre-rounded "Att betala" minus any
  ROT/RUT-avdrag (fakturamodellen: the deduction is a claim on Skatteverket, never on the customer). Reminders,
  dröjsmålsränta and the amount-to-pay line all start from this figure, not invoice.total, or a privatperson is
  dunned for the SKV share and charged interest on it."""
  return invoicing.get_amount_to_pay(invoice, company).to_pay


@dataclass(frozen=True, slots=True)
class ReminderEmailData:
  invoice: Row
  customer: Row
  company: Row
  reminder_level: ReminderLevel
  days_overdue: int
  # URL for the customer to mark as paid or dispute.
  action_url: str
  # Dröjsmålsränta + lagstadgad påminnelseavgift (Räntelagen §6, Lag 1981:739), computed and persisted on the
  # invoice_reminders row by the reminder cron. interest_amount is a share of the invoice total, so it carries the
  # INVOICE currency; reminder_fee is a fixed statutory krona amount and always SEK (REMINDER_FEE_CURRENCY). The
  # two are deliberately not summed here: calculate_reminder_amounts() derives the amount to pay per currency.
  interest_amount: Any
  interest_rate: Any  # annual rate as decimal (0.105 = 10.5%)
  interest_from_date: str
  interest_days: int
  reminder_fee: Any  # always SEK, never the invoice currency
  # Reply-To the message is sent with; without one the "Svara direkt på detta mejl" line is left out.
  reply_to: str | None = None


# The lagstadgad påminnelseavgift is a Swedish-krona statute: Lag (1981:739) om ersättning för inkassokostnader
# m.m. 2 §, with the amount fixed at 60 kr by förordning (1981:1057) 1 §. There is no conversion rule for a
# foreign-currency claim, and the reminder sender booked the fee 1510/3990 in SEK regardless of the invoice currency.
# So the fee is always quoted in SEK: rendering "60" with the invoice's currency code would demand roughly ten times
# the statutory amount from a EUR customer and would not match the receivable in the books.
REMINDER_FEE_CURRENCY = "SEK"


@dataclass(frozen=True, slots=True)
class ReminderAmounts:
  # Invoice currency (uppercased ISO code). Carries the invoice total + interest.
  currency: str
  # invoice total + dröjsmålsränta, plus the fee only when the invoice is itself in SEK.
  total_due: Decimal
  # The påminnelseavgift in SEK when the invoice is in another currency, so it has to be demanded alongside rather
  # than inside total_due. 0 when the fee is already folded into total_due.
  fee_due_separately: Decimal


def calculate_reminder_amounts(*, invoice_total: Any, interest_amount: Any, reminder_fee: Any, currency: str | None = None) -> ReminderAmounts:
  """Split the amount to pay per currency. Never returns a single scalar that mixes a foreign invoice currency
  with the SEK statutory fee."""
  code = (currency or REMINDER_FEE_CURRENCY).upper()
  fee_shares_invoice_currency = code == REMINDER_FEE_CURRENCY
  fee = js_round2(reminder_fee) if to_double(reminder_fee) > 0 else Decimal(0)
  total = to_double(invoice_total) + to_double(interest_amount) + (to_double(fee) if fee_shares_invoice_currency else 0.0)
  return ReminderAmounts(currency=code, total_due=js_round2(total), fee_due_separately=Decimal(0) if fee_shares_invoice_currency else fee)


def format_reminder_total_due(amounts: ReminderAmounts) -> str:
  """The amount to pay. When the statutory fee is in a different currency than the invoice it is appended as its
  own amount ("1 010,00 € + 60 kr") instead of being folded into a misleading single figure."""
  base = format_currency(amounts.total_due, amounts.currency)
  if amounts.fee_due_separately <= 0:
    return base
  return f"{base} + {format_currency(amounts.fee_due_separately, REMINDER_FEE_CURRENCY)}"


# Shown whenever a SEK fee rides along with a foreign-currency invoice.
REMINDER_FEE_CURRENCY_NOTE = (
  "Påminnelseavgiften är lagstadgad (Lag 1981:739) och anges i svenska kronor. "
  + "Den räknas inte om till fakturans valuta utan betalas som ett separat belopp i SEK."
)


@dataclass(frozen=True, slots=True)
class _LevelConfig:
  title: str
  tone: str
  days_after_due: int


REMINDER_CONFIG: dict[int, _LevelConfig] = {
  1: _LevelConfig(title="Vänlig påminnelse", tone="friendly", days_after_due=15),
  2: _LevelConfig(title="Andra påminnelsen", tone="firm", days_after_due=30),
  3: _LevelConfig(title="Slutlig påminnelse", tone="urgent", days_after_due=45),
}


def _level_key(reminder_level: int) -> ReminderLevelKey:
  return f"level_{reminder_level}"  # type: ignore[return-value]


# Placeholder keys available in company-editable reminder texts (company_settings.reminder_text_overrides).
REMINDER_EMAIL_PLACEHOLDER_KEYS = ("fakturanummer", "kundnamn", "förnamn", "företag", "fakturadatum", "förfallodatum", "belopp", "dagar")

# Default subject/body per reminder level, in placeholder-pattern form. Single source of truth: the stock mail
# renders these same patterns through the same substitution pipeline as company overrides, so the settings-UI
# prefill is exactly what goes out.
#
# Level 3 is deliberately an inkassovarning (final notice before collection), as Swedish practice expects: it names
# the 8-day window and that the claim is handed to inkasso with added statutory costs (lag 1981:739). TEXT only:
# fee and interest math live in the reminder processor and are unaffected by anything here or in overrides.
#
# The stock subject additionally gets ' (inkl. dröjsmålsränta)' appended when surcharges apply; an override
# replaces the whole line and gets no automatic suffix.
REMINDER_EMAIL_DEFAULT_TEXTS: dict[str, dict[str, str]] = {
  "level_1": {
    "subject": "Vänlig påminnelse: Faktura {fakturanummer} - {belopp}",
    "body": (
      "Vi vill påminna dig om att faktura {fakturanummer} förföll till betalning den {förfallodatum}. "
      + "Om du redan har betalat kan du bortse från denna påminnelse."
    ),
  },
  "level_2": {
    "subject": "Andra påminnelsen: Faktura {fakturanummer} - {belopp}",
    "body": (
      "Trots vår tidigare påminnelse har vi ännu inte mottagit betalning för faktura {fakturanummer} "
      + "som förföll den {förfallodatum}.\n\n"
      + "Vi ber dig vänligen att omgående reglera detta belopp för att undvika ytterligare åtgärder."
    ),
  },
  "level_3": {
    "subject": "Slutlig påminnelse: Faktura {fakturanummer} - {belopp}",
    "body": (
      "Detta är en slutlig påminnelse och inkassovarning gällande faktura {fakturanummer}.\n\n"
      + "Fakturan förföll till betalning den {förfallodatum} och vi har trots tidigare påminnelser "
      + "ännu inte mottagit din betalning.\n\n"
      + "Om full betalning inte har kommit oss tillhanda inom 8 dagar från detta meddelande "
      + "överlämnas fordran till inkasso, vilket medför ytterligare kostnader för dig enligt "
      + "lag (1981:739) om ersättning för inkassokostnader m.m."
    ),
  },
}


def _amounts_for(data: ReminderEmailData, company: Row) -> ReminderAmounts:
  return calculate_reminder_amounts(
    invoice_total=reminder_principal(data.invoice, company),
    interest_amount=data.interest_amount,
    reminder_fee=data.reminder_fee,
    currency=data.invoice.get("currency"),
  )


def _build_reminder_placeholder_values(data: ReminderEmailData) -> dict[str, str]:
  """Values for the fixed placeholder set. {belopp} is the amount to pay incl. surcharges via
  format_reminder_total_due, so a foreign-currency invoice with a SEK fee renders the two-amount form here too."""
  invoice, customer, company = data.invoice, data.customer, data.company
  full_name = js_trim(customer.get("name") or "")
  number = invoice.get("invoice_number")
  return {
    "fakturanummer": number if number is not None else "",
    "kundnamn": full_name,
    "förnamn": invoicing.customer_greeting_name(customer),
    "företag": get_company_display_name(company),
    "fakturadatum": format_date(invoice.get("invoice_date")),
    "förfallodatum": format_date(invoice.get("due_date")),
    "belopp": format_reminder_total_due(_amounts_for(data, company)),
    "dagar": js_str(data.days_overdue),
  }


def _resolve_reminder_texts(company: Row, reminder_level: int, values: dict[str, str]) -> tuple[str | None, str | None]:
  """The company's custom (subject, body) for one level. Per-field fallback: missing / non-string /
  whitespace-only values are None and the caller renders the default pattern. Returns RAW substituted strings."""
  overrides = company.get("reminder_text_overrides")
  level_texts = overrides.get(_level_key(reminder_level)) if isinstance(overrides, Mapping) else None
  if not isinstance(level_texts, Mapping):
    return None, None

  def pick(v: Any) -> str | None:
    return apply_placeholders(js_trim(v), values) if isinstance(v, str) and js_trim(v) != "" else None

  return pick(level_texts.get("subject")), pick(level_texts.get("body"))


def _resolve_reminder_body(data: ReminderEmailData) -> str:
  """Effective body for one level: the override if present, else the default pattern, both substituted."""
  values = _build_reminder_placeholder_values(data)
  _, body = _resolve_reminder_texts(data.company, data.reminder_level, values)
  return body if body is not None else apply_placeholders(REMINDER_EMAIL_DEFAULT_TEXTS[_level_key(data.reminder_level)]["body"], values)


_PARAGRAPH_BREAK = re.compile(r"(?:\r?\n){2,}")
_NEWLINE = re.compile(r"\r\n|\r|\n")


def _reminder_body_to_html(body: str, reminder_level: int) -> str:
  """Blank-line separated paragraphs -> <p> blocks; single newlines -> <br>. Escape FIRST so user-authored overrides
  cannot inject markup. The final level's opening paragraph keeps the red emphasis regardless of override: the
  inkassovarning must not look like a routine note."""
  paragraphs = []
  for index, paragraph in enumerate(_PARAGRAPH_BREAK.split(body)):
    emphasis = " color: #dc2626; font-weight: 500;" if reminder_level == 3 and index == 0 else ""
    html = _NEWLINE.sub("<br>", escape_html(paragraph))
    paragraphs.append(f'<p style="margin: 0 0 15px 0;{emphasis}">{html}</p>')
  return "\n        ".join(paragraphs)


def _interest_rate_percent(interest_rate: Any) -> str:
  # (interestRate * 100).toLocaleString('sv-SE', {minimumFractionDigits: 0, maximumFractionDigits: 2})
  return intl_decimal(to_double(interest_rate) * 100, locale="sv-SE", minimum_fraction_digits=0, maximum_fraction_digits=2)


def _greeting(customer: Row) -> str:
  name = invoicing.customer_greeting_name(customer)
  return f"Hej{f' {name}' if name else ''},"


def generate_reminder_email_html(data: ReminderEmailData) -> str:
  invoice, customer, reminder_level = data.invoice, data.customer, data.reminder_level
  # Payment details follow the invoice currency, same as the invoice email and PDF: a EUR reminder must never print
  # the SEK account's IBAN.
  company = invoicing.company_with_invoice_payment_account(data.company, invoice.get("currency"), invoice.get("payment_details"))
  config = REMINDER_CONFIG[reminder_level]
  interest_rate_percent = _interest_rate_percent(data.interest_rate)
  has_interest = to_double(data.interest_amount) > 0
  has_fee = to_double(data.reminder_fee) > 0
  has_surcharges = has_interest or has_fee
  amounts = _amounts_for(data, company)
  fee_in_other_currency = amounts.fee_due_separately > 0

  # Different styling based on urgency
  header_color = "#dc2626" if reminder_level == 3 else "#ea580c" if reminder_level == 2 else "#2563eb"
  button_color = header_color
  number = js_str(invoice.get("invoice_number"))
  currency = invoice.get("currency")

  interest_row = (
    f"""
          <tr>
            <td style="padding: 8px 0; color: #666; font-size: 14px;">
              Dröjsmålsränta ({interest_rate_percent}% per år, {js_str(data.interest_days)} dagar):
            </td>
            <td style="padding: 8px 0; text-align: right; font-weight: 500;">{format_currency(data.interest_amount, currency)}</td>
          </tr>
          """
    if has_interest
    else ""
  )
  fee_row = (
    f"""
          <tr>
            <td style="padding: 8px 0; color: #666; font-size: 14px;">Påminnelseavgift:</td>
            <td style="padding: 8px 0; text-align: right; font-weight: 500;">{format_currency(data.reminder_fee, REMINDER_FEE_CURRENCY)}</td>
          </tr>
          """
    if has_fee
    else ""
  )
  surcharge_rule = (
    """
          <tr>
            <td colspan="2" style="padding: 12px 0 8px 0; border-top: 1px solid #e5e7eb;"></td>
          </tr>
          """
    if has_surcharges
    else ""
  )
  fee_note = (
    f"""
          <tr>
            <td colspan="2" style="padding: 10px 0 0 0; color: #666; font-size: 12px; line-height: 1.5;">
              {REMINDER_FEE_CURRENCY_NOTE}
            </td>
          </tr>
          """
    if fee_in_other_currency
    else ""
  )
  questions = (
    """
        <p style="margin: 0 0 10px 0; color: #666; font-size: 14px;">
          Har du frågor? Svara direkt på detta mejl så hjälper vi dig.
        </p>
        """
    if data.reply_to
    else ""
  )
  org_line = (
    f"""
        <p style="margin: 10px 0 0 0; color: #999; font-size: 12px;">
          Org.nr: {js_str(company.get("org_number"))}
          {f" | VAT: {js_str(company.get('vat_number'))}" if company.get("vat_number") else ""}
        </p>
        """
    if company.get("org_number")
    else ""
  )

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{config.title} - Faktura {number}</title>
</head>
<body style="margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333; background-color: #f9fafb;">
  <div style="max-width: 600px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: white; border-radius: 12px; padding: 40px; box-shadow: 0 1px 3px rgba(0,0,0,0.1);">
      <!-- Header -->
      <div style="text-align: center; margin-bottom: 30px;">
        <div style="display: inline-block; background: {header_color}15; color: {header_color}; padding: 8px 16px; border-radius: 20px; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.5px;">
          {config.title}
        </div>
      </div>

      <!-- Title -->
      <h1 style="margin: 0 0 20px 0; font-size: 22px; font-weight: 600; color: #111; text-align: center;">
        Faktura {number} förföll för {js_str(data.days_overdue)} dagar sedan
      </h1>

      <!-- Greeting and Message -->
      <div style="margin-bottom: 30px;">
        <p style="margin: 0 0 15px 0;">
          {escape_html(_greeting(customer))}
        </p>

        {_reminder_body_to_html(_resolve_reminder_body(data), reminder_level)}
      </div>

      <!-- Invoice Summary Box -->
      <div style="background: #f8f9fa; border-radius: 8px; padding: 25px; margin-bottom: 30px; border-left: 4px solid {header_color};">
        <table style="width: 100%; border-collapse: collapse;">
          <tr>
            <td style="padding: 8px 0; color: #666; font-size: 14px;">Fakturanummer:</td>
            <td style="padding: 8px 0; text-align: right; font-weight: 500;">{number}</td>
          </tr>
          <tr>
            <td style="padding: 8px 0; color: #666; font-size: 14px;">Fakturadatum:</td>
            <td style="padding: 8px 0; text-align: right;">{format_date(invoice.get("invoice_date"))}</td>
          </tr>
          <tr>
            <td style="padding: 8px 0; color: #666; font-size: 14px;">Förfallodatum:</td>
            <td style="padding: 8px 0; text-align: right; color: #dc2626; font-weight: 500;">
              {format_date(invoice.get("due_date"))}
            </td>
          </tr>
          <tr>
            <td colspan="2" style="padding: 15px 0 8px 0; border-top: 1px solid #e5e7eb;"></td>
          </tr>
          <tr>
            <td style="padding: 8px 0; color: #666; font-size: 14px;">Ursprungligt belopp:</td>
            <td style="padding: 8px 0; text-align: right; font-weight: 500;">{format_currency(reminder_principal(invoice, company), currency)}</td>
          </tr>
          {interest_row}
          {fee_row}
          {surcharge_rule}
          <tr>
            <td style="padding: 8px 0; font-size: 18px; font-weight: 600;">Att betala:</td>
            <td style="padding: 8px 0; text-align: right; font-size: 18px; font-weight: 600; color: {header_color};">
              {format_reminder_total_due(amounts)}
            </td>
          </tr>
          {fee_note}
        </table>
      </div>

      <!-- Payment Details -->
      <div style="margin-bottom: 30px;">
        <h2 style="margin: 0 0 15px 0; font-size: 16px; font-weight: 600; color: #111;">
          Betalningsinformation
        </h2>
        <table style="width: 100%; border-collapse: collapse;">
          {payment_rows_html(invoice_email_payment_rows(company, invoice, "sv"), "          ")}
        </table>
      </div>

      <!-- Action Buttons -->
      <div style="text-align: center; margin-bottom: 30px;">
        <p style="margin: 0 0 20px 0; color: #666; font-size: 14px;">
          Har du redan betalat eller har frågor om fakturan?
        </p>
        <a href="{data.action_url}" style="display: inline-block; background: {button_color}; color: white; padding: 14px 28px; border-radius: 8px; text-decoration: none; font-weight: 500; font-size: 14px;">
          Hantera faktura
        </a>
      </div>

      <!-- Footer -->
      <div style="padding-top: 20px; border-top: 1px solid #e5e7eb;">
        {questions}
        <p style="margin: 0; color: #666; font-size: 14px;">
          Med vänliga hälsningar,<br>
          <strong>{get_company_display_name(company)}</strong>
        </p>
        {org_line}
      </div>
    </div>

    <!-- Unsubscribe note -->
    <p style="text-align: center; margin-top: 20px; color: #999; font-size: 12px;">
      Detta är ett automatiskt meddelande angående en obetald faktura.
    </p>
  </div>
</body>
</html>
"""  # noqa: E501


def generate_reminder_email_text(data: ReminderEmailData) -> str:
  invoice, customer, reminder_level = data.invoice, data.customer, data.reminder_level
  company = invoicing.company_with_invoice_payment_account(data.company, invoice.get("currency"), invoice.get("payment_details"))
  config = REMINDER_CONFIG[reminder_level]
  interest_rate_percent = _interest_rate_percent(data.interest_rate)
  has_interest = to_double(data.interest_amount) > 0
  has_fee = to_double(data.reminder_fee) > 0
  amounts = _amounts_for(data, company)
  number = js_str(invoice.get("invoice_number"))
  currency = invoice.get("currency")

  text = f"{config.title.upper()}\n"
  text += f"Faktura {number} förföll för {js_str(data.days_overdue)} dagar sedan\n"
  text += "=" * 50 + "\n\n"

  text += f"{_greeting(customer)}\n\n"

  text += f"{_resolve_reminder_body(data)}\n\n"

  text += "Fakturasammanfattning:\n"
  text += "-" * 30 + "\n"
  text += f"Fakturanummer: {number}\n"
  text += f"Fakturadatum: {format_date(invoice.get('invoice_date'))}\n"
  text += f"Förfallodatum: {format_date(invoice.get('due_date'))}\n"
  text += f"Ursprungligt belopp: {format_currency(reminder_principal(invoice, company), currency)}\n"
  if has_interest:
    text += f"Dröjsmålsränta ({interest_rate_percent}% per år, {js_str(data.interest_days)} dagar): {format_currency(data.interest_amount, currency)}\n"
  if has_fee:
    text += f"Påminnelseavgift: {format_currency(data.reminder_fee, REMINDER_FEE_CURRENCY)}\n"
  text += f"Att betala: {format_reminder_total_due(amounts)}\n"
  text += "-" * 30 + "\n"
  if amounts.fee_due_separately > 0:
    text += f"{REMINDER_FEE_CURRENCY_NOTE}\n"
  text += "\n"

  text += "Betalningsinformation:\n"
  # Same rows as the invoice email and the PDF payment box (OCR included).
  for row in invoice_email_payment_rows(company, invoice, "sv"):
    text += f"{row.label} {row.value}\n"
  text += "\n"

  text += "Har du redan betalat eller har frågor om fakturan?\n"
  text += f"Hantera faktura: {data.action_url}\n\n"

  if data.reply_to:
    text += "Har du frågor? Svara direkt på detta mejl så hjälper vi dig.\n\n"
  text += "Med vänliga hälsningar,\n"
  text += f"{get_company_display_name(company)}\n"

  if company.get("org_number"):
    text += f"\nOrg.nr: {js_str(company['org_number'])}"
    if company.get("vat_number"):
      text += f" | VAT: {js_str(company['vat_number'])}"
    text += "\n"

  return text


def generate_reminder_email_subject(data: ReminderEmailData) -> str:
  """The reminder subject. When dröjsmålsränta or påminnelseavgift apply they are surfaced in the subject so the
  customer sees the true amount to pay before opening the mail. {belopp} comes from format_reminder_total_due: a SEK
  fee on a foreign-currency invoice renders as two amounts in two currencies, never one mixed scalar."""
  has_surcharges = to_double(data.interest_amount) > 0 or to_double(data.reminder_fee) > 0
  values = _build_reminder_placeholder_values(data)
  subject, _ = _resolve_reminder_texts(data.company, data.reminder_level, values)
  if subject is not None:
    # An override owns the whole line: no automatic surcharge suffix.
    return sanitize_subject_line(subject)

  suffix = " (inkl. dröjsmålsränta)" if has_surcharges else ""
  stock = apply_placeholders(REMINDER_EMAIL_DEFAULT_TEXTS[_level_key(data.reminder_level)]["subject"], values)
  return sanitize_subject_line(f"{stock}{suffix}")


type ReminderDaysConfig = dict[int, Any]


def _is_js_integer(value: Any) -> bool:
  if isinstance(value, bool):
    return False
  if isinstance(value, int):
    return True
  if isinstance(value, float | Decimal):
    return value == value and value not in (float("inf"), float("-inf")) and value == int(value)
  return False


def get_reminder_days_config(settings: Mapping[str, Any] | None = None) -> ReminderDaysConfig:
  """Days after the due date for each reminder level: the company's reminder_days_level_* when all three are whole
  numbers in 1..365 and strictly increasing, else the defaults (15, 30, 45)."""
  defaults: ReminderDaysConfig = {level: config.days_after_due for level, config in REMINDER_CONFIG.items()}

  def configured_value(level: int) -> Any:
    value = settings.get(f"reminder_days_level_{level}") if settings is not None else None
    return value if value is not None else defaults[level]

  configured: ReminderDaysConfig = {level: configured_value(level) for level in (1, 2, 3)}
  try:
    valid = all(_is_js_integer(days) and 1 <= days <= 365 for days in configured.values()) and configured[1] < configured[2] and configured[2] < configured[3]
  except TypeError:
    valid = False
  return configured if valid else defaults
