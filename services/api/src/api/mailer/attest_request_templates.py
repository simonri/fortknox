# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The Godkänn / Neka mail for one supplier invoice; port of src/lib/email/attest-request-templates.ts."""

from dataclasses import dataclass
from decimal import Decimal

from api.common.format import format_currency, format_date
from api.companies import service as companies
from api.mailer.attest_mail_layout import SANS, escape_html

# The template's name, as the send log speaks of it.
ATTEST_REQUEST_TEMPLATE = "supplier_invoice_attest_request"


@dataclass(frozen=True, slots=True)
class AttestRequestEmailData:
  company_name: str
  supplier_name: str
  # The supplier's invoice number, or None (the ankomstnummer is shown instead).
  invoice_number: str | None
  arrival_number: int
  total: Decimal
  currency: str
  due_date: str
  # Who registered the invoice, when known.
  registered_by: str | None
  approve_url: str
  reject_url: str
  # ISO instant the links run out.
  expires_at: str
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def _invoice_label(data: AttestRequestEmailData) -> str:
  return f"faktura {data.invoice_number}" if data.invoice_number else f"ankomstnummer {data.arrival_number}"


def generate_attest_request_email_subject(data: AttestRequestEmailData) -> str:
  return f"Attestera {data.supplier_name} {format_currency(data.total, data.currency)}"


def generate_attest_request_email_html(data: AttestRequestEmailData) -> str:
  """Plain and short: which invoice, how much, when it falls due and who registered it, then the two buttons with
  their URLs in clear text beside them (so the mail does not pattern-match phishing). Both open the invoice's page,
  which shows the PDF and asks for nothing but the decision and an optional comment. The recipient is a member of a
  Swedish company acting in its books, so Swedish only, like the other attest surfaces."""
  app_name = data.app_name if data.app_name is not None else companies.get_branding().app_name
  company = escape_html(data.company_name)
  supplier = escape_html(data.supplier_name)
  amount = escape_html(format_currency(data.total, data.currency))
  label = escape_html(_invoice_label(data))
  approve = escape_html(data.approve_url)
  reject = escape_html(data.reject_url)
  registered = f" {escape_html(data.registered_by)} har registrerat den." if data.registered_by else ""

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Attestera {supplier} {amount}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{escape_html(app_name.upper())}</p>
      <h1 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #111;">Attestera {supplier} {amount}</h1>
      <p style="margin: 0 0 16px 0; font-size: 15px;">
        En leverantörsfaktura till {company} väntar på din attest: {label} från <strong>{supplier}</strong> på <strong>{amount}</strong>, förfaller {escape_html(format_date(data.due_date))}.{registered}
      </p>
      <p style="margin: 0 0 16px 0; font-size: 15px;">
        Fakturan betalas inte förrän den är attesterad. Länkarna öppnar fakturan, där du ser underlaget och svarar. Du behöver inte logga in.
      </p>
      <div style="margin: 28px 0;">
        <a href="{approve}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500; margin-right: 8px;">Godkänn</a>
        <a href="{reject}" style="display: inline-block; background: #fff; color: #111; text-decoration: none; padding: 11px 27px; border-radius: 8px; font-size: 14px; font-weight: 500; border: 1px solid #d4d4d4;">Neka</a>
      </div>
      <p style="margin: 0 0 16px 0; font-size: 13px; color: #666; word-break: break-all;">
        Länken går till: <a href="{approve}" style="color: #666;">{approve}</a>
      </p>
      <p style="margin: 0; font-size: 13px; color: #999;">
        Länken är personlig, gäller i sju dagar och kan användas en gång. Om du inte väntade dig det här mejlet kan du bortse från det. Du kan stänga av mejlen under Inställningar, Attest.
      </p>
    </div>
  </div>
</body>
</html>"""


def generate_attest_request_email_text(data: AttestRequestEmailData) -> str:
  amount = format_currency(data.total, data.currency)
  registered = f" {data.registered_by} har registrerat den." if data.registered_by else ""
  return "\n".join(
    [
      f"En leverantörsfaktura till {data.company_name} väntar på din attest: {_invoice_label(data)} från {data.supplier_name} på {amount}, förfaller {format_date(data.due_date)}.{registered}",
      "",
      "Fakturan betalas inte förrän den är attesterad. Länkarna öppnar fakturan, där du ser underlaget och svarar. Du behöver inte logga in.",
      "",
      f"Godkänn: {data.approve_url}",
      f"Neka: {data.reject_url}",
      "",
      "Länken är personlig, gäller i sju dagar och kan användas en gång. Om du inte väntade dig det här mejlet kan du bortse från det. Du kan stänga av mejlen under Inställningar, Attest.",
    ]
  )
