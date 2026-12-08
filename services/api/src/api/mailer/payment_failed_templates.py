# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The mail about payments the bank did not carry out; port of src/lib/email/payment-failed-templates.ts."""

from dataclasses import dataclass
from decimal import Decimal

from api.common.format import format_currency, format_date
from api.companies import service as companies
from api.mailer.attest_mail_layout import SANS
from api.mailer.user_text import escape_html, sanitize_subject_line

# The template's name, as the send log speaks of it.
PAYMENT_FAILED_TEMPLATE = "payment_failed"


@dataclass(frozen=True, slots=True)
class PaymentFailedEmailLine:
  """One payment the bank did not carry out."""

  # Who the payment was to.
  payee: str
  # "faktura 1042" for a supplier invoice; None for anything else.
  invoice_label: str | None
  amount: Decimal
  currency: str
  # The day the payment was to be made (ISO date).
  execution_date: str
  # Why, one or two sentences: the bank's reason in words when it is known.
  reason: str


@dataclass(frozen=True, slots=True)
class PaymentFailedEmailData:
  # The company the payments were to leave from.
  company_name: str
  payments: list[PaymentFailedEmailLine]
  # Betalningar on the company's brand host.
  payments_url: str
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def generate_payment_failed_email_subject(data: PaymentFailedEmailData) -> str:
  only = data.payments[0] if data.payments else None
  return sanitize_subject_line(
    f"Betalningen till {only.payee} gick inte igenom"
    if len(data.payments) == 1 and only
    else f"{len(data.payments)} betalningar från {data.company_name} gick inte igenom"
  )


def _line_facts(line: PaymentFailedEmailLine) -> str:
  parts = [format_currency(line.amount, line.currency), line.invoice_label, f"betalningsdag {format_date(line.execution_date)}"]
  return ", ".join(p for p in parts if p)


def _lead(data: PaymentFailedEmailData) -> str:
  return (
    f"Banken har inte genomfört den här betalningen från {data.company_name}, så mottagaren har inte fått pengarna."
    if len(data.payments) == 1
    else f"Banken har inte genomfört de här betalningarna från {data.company_name}, så mottagarna har inte fått pengarna."
  )


def _next_step(app_name: str) -> str:
  return f"Åtgärda orsaken och gör en ny betalning, i {app_name} eller i internetbanken."


def _why_you(app_name: str) -> str:
  return f"Du får det här mejlet för att du skapade, godkände eller signerade betalningen i {app_name}."


def _app_name(data: PaymentFailedEmailData) -> str:
  return data.app_name if data.app_name is not None else companies.get_branding().app_name


def generate_payment_failed_email_html(data: PaymentFailedEmailData) -> str:
  """Plain and calm, the tone of the signing request: what did not happen, each payment with its reason, what to do,
  and the way to Betalningar with its URL in clear text beside the button. No link per invoice: a person in several
  companies lands in the active one, and Betalningar exists in every company. The recipients made the payments, so
  Swedish only, like every payment mail."""
  app_name = _app_name(data)
  url = escape_html(data.payments_url)
  title = "Betalningen gick inte igenom" if len(data.payments) == 1 else f"{len(data.payments)} betalningar gick inte igenom"
  items = "".join(
    f"""
        <li style="margin: 0 0 12px 0;">
          <strong>{escape_html(line.payee)}</strong>, {escape_html(_line_facts(line))}<br>
          <span style="color: #666;">{escape_html(line.reason)}</span>
        </li>"""
    for line in data.payments
  )

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escape_html(title)}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{escape_html(app_name.upper())}</p>
      <h1 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #111;">{escape_html(title)}</h1>
      <p style="margin: 0 0 16px 0; font-size: 15px;">{escape_html(_lead(data))}</p>
      <ul style="margin: 0 0 16px 0; padding-left: 20px; font-size: 15px;">{items}
      </ul>
      <p style="margin: 0 0 16px 0; font-size: 15px;">{escape_html(_next_step(app_name))}</p>
      <div style="margin: 28px 0;">
        <a href="{url}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">Öppna Betalningar</a>
      </div>
      <p style="margin: 0 0 16px 0; font-size: 13px; color: #666; word-break: break-all;">
        Länken går till: <a href="{url}" style="color: #666;">{url}</a>
      </p>
      <p style="margin: 0; font-size: 13px; color: #999;">{escape_html(_why_you(app_name))}</p>
    </div>
  </div>
</body>
</html>"""


def generate_payment_failed_email_text(data: PaymentFailedEmailData) -> str:
  app_name = _app_name(data)
  lines = [_lead(data), ""]
  for line in data.payments:
    lines.extend([f"- {line.payee}, {_line_facts(line)}", f"  {line.reason}"])
  lines.extend(["", _next_step(app_name), "", f"Öppna Betalningar: {data.payments_url}", "", _why_you(app_name)])
  return "\n".join(lines)
