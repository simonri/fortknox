# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The payment signing link mail to the firmatecknare; port of src/lib/email/payment-signing-request-templates.ts."""

from dataclasses import dataclass
from decimal import Decimal

from api.common.format import format_currency
from api.common.zod import js_trim
from api.companies import service as companies
from api.mailer.attest_mail_layout import SANS, escape_html
from api.transactions.payments import signing_link_expiry

# The template's name, as the send log speaks of it.
PAYMENT_SIGNING_REQUEST_TEMPLATE = "payment_signing_request"


@dataclass(frozen=True, slots=True)
class PaymentSigningRequestEmailData:
  # The company the payments leave from.
  company_name: str
  # Who asks: the byrå's name, the sender's name, or the company's own.
  requester: str
  order_count: int
  total_amount: Decimal
  currency: str
  signing_url: str
  # ISO instant the link runs out.
  expires_at: str
  # The sender's message to the signer, when they wrote one.
  note: str | None = None
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def _payments_phrase(count: int) -> str:
  """ "3 betalningar" / "en betalning"."""
  return "en betalning" if count == 1 else f"{count} betalningar"


def _note(data: PaymentSigningRequestEmailData) -> str:
  return js_trim(data.note) if data.note is not None else ""


def generate_payment_signing_request_email_subject(data: PaymentSigningRequestEmailData) -> str:
  return f"Signera {_payments_phrase(data.order_count)} från {data.company_name} med BankID"


def generate_payment_signing_request_email_html(data: PaymentSigningRequestEmailData) -> str:
  """Plain and calm, the tone of the signatory link for the bank: who asks, how many payments and how much, what to
  have ready, the link with its URL in clear text beside the button (so it does not pattern-match phishing), and when
  the link runs out. Nothing is paid until the recipient signs with BankID at the bank. The recipient is a
  firmatecknare, so Swedish only."""
  app_name = data.app_name if data.app_name is not None else companies.get_branding().app_name
  company = escape_html(data.company_name)
  requester = escape_html(data.requester)
  total = escape_html(format_currency(data.total_amount, data.currency))
  url = escape_html(data.signing_url)
  expiry = escape_html(signing_link_expiry.format_signing_link_expiry(data.expires_at))
  note = _note(data)
  note_block = (
    f'<p style="margin: 0 0 16px 0; font-size: 15px; padding-left: 12px; border-left: 3px solid #e5e5e5; white-space: pre-line;">{escape_html(note)}</p>'
    if note
    else ""
  )

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Signera betalningar från {company}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{escape_html(app_name.upper())}</p>
      <h1 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #111;">Signera betalningar från {company}</h1>
      <p style="margin: 0 0 16px 0; font-size: 15px;">
        <strong>{requester}</strong> har förberett {_payments_phrase(data.order_count)} från {company} på totalt <strong>{total}</strong> och ber dig som firmatecknare att signera med BankID.
      </p>
      {note_block}
      <p style="margin: 0 0 16px 0; font-size: 15px;">
        Ha det här redo: BankID, och behörighet att betala från företagets konto hos banken. Öppna länken, granska betalningarna och signera. Inget betalas förrän du har signerat.
      </p>
      <div style="margin: 28px 0;">
        <a href="{url}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">Granska och signera</a>
      </div>
      <p style="margin: 0 0 16px 0; font-size: 13px; color: #666; word-break: break-all;">
        Länken går till: <a href="{url}" style="color: #666;">{url}</a>
      </p>
      <p style="margin: 0 0 8px 0; font-size: 13px; color: #999;">
        Länken är personlig och gäller till {expiry}. Om du inte väntade dig det här mejlet kan du bortse från det.
      </p>
      <p style="margin: 0; font-size: 13px; color: #999;">
        Betalningarna initieras via Open Payments Europe AB, betalningsinstitut under Finansinspektionens tillsyn.
      </p>
    </div>
  </div>
</body>
</html>"""


def generate_payment_signing_request_email_text(data: PaymentSigningRequestEmailData) -> str:
  total = format_currency(data.total_amount, data.currency)
  lines = [
    f"{data.requester} har förberett {_payments_phrase(data.order_count)} från {data.company_name} på totalt {total} och ber dig som firmatecknare att signera med BankID."
  ]
  note = _note(data)
  if note:
    lines.extend(["", note])
  lines.extend(
    [
      "",
      "Ha det här redo: BankID, och behörighet att betala från företagets konto hos banken. Öppna länken, granska betalningarna och signera. Inget betalas förrän du har signerat.",
      "",
      f"Granska och signera: {data.signing_url}",
      "",
      f"Länken är personlig och gäller till {signing_link_expiry.format_signing_link_expiry(data.expires_at)}. Om du inte väntade dig det här mejlet kan du bortse från det.",
      "",
      "Betalningarna initieras via Open Payments Europe AB, betalningsinstitut under Finansinspektionens tillsyn.",
    ]
  )
  return "\n".join(lines)
