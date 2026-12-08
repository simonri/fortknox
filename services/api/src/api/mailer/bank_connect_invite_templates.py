# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The signatory link mail for a bank consent; port of src/lib/email/bank-connect-invite-templates.ts."""

from dataclasses import dataclass

from api.companies import service as companies
from api.mailer.attest_mail_layout import SANS, escape_html

# The template's name, as the send log and the invite row speak of it.
BANK_CONNECT_INVITE_TEMPLATE = "bank_connect_invite"


@dataclass(frozen=True, slots=True)
class BankConnectInviteEmailData:
  # The company whose bank is to be connected.
  company_name: str
  # Who asks: the byrå's name when the sender acts through the company's team, else the company's own name.
  requester: str
  # The bank, when the sender chose one; None lets the firmatecknare pick on the page.
  bank_name: str | None
  invite_url: str
  # The payments verification is offered after the consent.
  offer_payments: bool
  # Brand override (WL-13): the app name of the company's brand. None = platform default.
  app_name: str | None = None


def _at_bank(bank_name: str | None) -> str:
  """ "Swedbank" becomes "hos Swedbank"; no bank, no phrase."""
  return f" hos {bank_name}" if bank_name else ""


def _app_name(data: BankConnectInviteEmailData) -> str:
  return data.app_name if data.app_name is not None else companies.get_branding().app_name


def generate_bank_connect_invite_email_subject(data: BankConnectInviteEmailData) -> str:
  return f"Koppla banken för {data.company_name} med BankID"


_PAYMENTS = "Efteråt kan du också verifiera företaget för betalningar via banken (kundkännedom hos betalningsleverantören). Det tar cirka fem minuter med BankID och är frivilligt."


def generate_bank_connect_invite_email_html(data: BankConnectInviteEmailData) -> str:
  """Plain and calm, the tone of the consent-expiry mails: who asks, what it is, what to have ready, the link with
  its URL in clear text beside the button (so it does not pattern-match phishing), and how long the link holds. The
  recipient is a firmatecknare, so the mail is Swedish only."""
  app_name = _app_name(data)
  company = escape_html(data.company_name)
  requester = escape_html(data.requester)
  bank = escape_html(data.bank_name) if data.bank_name else None
  url = escape_html(data.invite_url)
  payments_line = f'<p style="margin: 0 0 16px 0; font-size: 15px;">{_PAYMENTS}</p>' if data.offer_payments else ""

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Koppla banken för {company}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{escape_html(app_name.upper())}</p>
      <h1 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #111;">Koppla banken för {company}</h1>
      <p style="margin: 0 0 16px 0; font-size: 15px;">
        <strong>{requester}</strong> ber dig som firmatecknare att koppla {company}s bankkonto{_at_bank(bank)} till {escape_html(app_name)}, så att transaktionerna hämtas automatiskt till bokföringen.
      </p>
      <p style="margin: 0 0 16px 0; font-size: 15px;">
        Ha det här redo: BankID, och behörighet till företagets konton hos banken. Det tar några minuter: öppna länken, {"signera" if bank else "välj bank, signera"} med BankID och välj vilka konton som ska hämtas.
      </p>
      {payments_line}
      <div style="margin: 28px 0;">
        <a href="{url}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">Koppla banken</a>
      </div>
      <p style="margin: 0 0 16px 0; font-size: 13px; color: #666; word-break: break-all;">
        Länken går till: <a href="{url}" style="color: #666;">{url}</a>
      </p>
      <p style="margin: 0 0 8px 0; font-size: 13px; color: #999;">
        Länken är personlig och giltig i 7 dagar. Om du inte väntade dig det här mejlet kan du bortse från det.
      </p>
      <p style="margin: 0; font-size: 13px; color: #999;">
        Bankdata hämtas via Open Payments Europe AB, betalningsinstitut under Finansinspektionens tillsyn.
      </p>
    </div>
  </div>
</body>
</html>"""


def generate_bank_connect_invite_email_text(data: BankConnectInviteEmailData) -> str:
  app_name = _app_name(data)
  lines = [
    f"{data.requester} ber dig som firmatecknare att koppla {data.company_name}s bankkonto{_at_bank(data.bank_name)} till {app_name}, så att transaktionerna hämtas automatiskt till bokföringen.",
    "",
    f"Ha det här redo: BankID, och behörighet till företagets konton hos banken. Det tar några minuter: öppna länken, {'signera' if data.bank_name else 'välj bank, signera'} med BankID och välj vilka konton som ska hämtas.",
  ]
  if data.offer_payments:
    lines.extend(["", _PAYMENTS])
  lines.extend(
    [
      "",
      f"Koppla banken: {data.invite_url}",
      "",
      "Länken är personlig och giltig i 7 dagar. Om du inte väntade dig det här mejlet kan du bortse från det.",
      "",
      "Bankdata hämtas via Open Payments Europe AB, betalningsinstitut under Finansinspektionens tillsyn.",
    ]
  )
  return "\n".join(lines)
