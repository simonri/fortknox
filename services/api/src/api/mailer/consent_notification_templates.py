"""Bank consent expiry notification mail; port of src/lib/email/consent-notification-templates.ts.

Tone and layout are deliberately calm: a PSD2 consent running out is routine, not an incident. No red, no urgency
chrome; the mail is signed by the app (never the recipient's own company), states plainly why the recipient got
it, and shows the destination URL in plain text next to the button so it does not pattern-match phishing.
"""

from dataclasses import dataclass

from api.common.js_json import js_number
from api.companies import service as companies

_SERIF = "Georgia, 'Times New Roman', serif"
_SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"


@dataclass(frozen=True, slots=True)
class ConsentExpiryEmailData:
  bank_name: str
  days_until_expiry: int | float
  renewal_url: str
  # The company the bank connection belongs to. Shown so the recipient knows which of their companies the mail
  # concerns; never used as the sender.
  company_name: str
  is_expired: bool


def _dagar(n: int | float) -> str:
  return f"{js_number(n)} {'dag' if n == 1 else 'dagar'}"


def generate_consent_expiry_email_html(data: ConsentExpiryEmailData) -> str:
  bank_name, renewal_url, company_name = data.bank_name, data.renewal_url, data.company_name
  branding = companies.get_branding()
  app_name, support_email = branding.app_name, branding.support_email

  title = "Bankkopplingen behöver förnyas" if data.is_expired else f"Bankkopplingen löper ut om {_dagar(data.days_until_expiry)}"

  intro = (
    f"Banksamtycket för <strong>{bank_name}</strong> har löpt ut och den automatiska hämtningen av nya transaktioner är pausad."
    if data.is_expired
    else f"Banksamtycket för <strong>{bank_name}</strong> löper ut om {_dagar(data.days_until_expiry)}."
  )

  explanation = (
    "Det här är väntat: av säkerhetsskäl gäller ett banksamtycke (PSD2) bara en begränsad tid, och därefter behöver det godkännas på nytt hos banken."
  )

  consequence = (
    "Ingenting har försvunnit. Redan hämtade transaktioner och din bokföring påverkas inte, och när kopplingen är förnyad hämtas mellanliggande transaktioner ikapp."  # noqa: E501
    if data.is_expired
    else "Förnya gärna i förväg så fortsätter transaktionerna att hämtas utan avbrott. Din bokföring påverkas inte."
  )

  company_row = (
    f"""
        <tr>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; border-bottom: 1px solid #ececea; color: #9ca3af;">Företag</td>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; border-bottom: 1px solid #ececea; color: #111111;">{company_name}</td>
        </tr>
        """
    if company_name
    else ""
  )
  for_company = f" för {company_name}" if company_name else ""

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {_SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 560px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border: 1px solid #e7e5e0; border-radius: 12px; padding: 40px;">

      <div style="font-family: {_SERIF}; font-size: 19px; color: #111111; margin-bottom: 28px;">
        {app_name}
      </div>

      <h1 style="margin: 0 0 16px 0; font-family: {_SERIF}; font-size: 23px; font-weight: 400; color: #111111; line-height: 1.3;">
        {title}
      </h1>

      <p style="margin: 0 0 14px 0; font-size: 15px;">{intro}</p>
      <p style="margin: 0 0 14px 0; font-size: 15px;">{explanation}</p>
      <p style="margin: 0 0 28px 0; font-size: 15px;">{consequence}</p>

      <table role="presentation" style="width: 100%; border-collapse: collapse; margin-bottom: 28px; font-size: 14px;">
        <tr>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; color: #9ca3af; width: 90px;">Bank</td>
          <td style="padding: 8px 0; border-top: 1px solid #ececea; color: #111111;">{bank_name}</td>
        </tr>
        {company_row}
      </table>

      <div style="margin-bottom: 12px;">
        <a href="{renewal_url}" style="display: inline-block; background: #1a1a1a; color: #ffffff; padding: 12px 26px; border-radius: 99px; text-decoration: none; font-weight: 500; font-size: 14px;">
          Förnya bankkopplingen
        </a>
      </div>

      <p style="margin: 0 0 32px 0; font-size: 13px; color: #9ca3af;">
        Knappen leder till {renewal_url}.<br>
        Du kan också logga in som vanligt och gå till Inställningar och sedan Bank.
      </p>

      <div style="padding-top: 20px; border-top: 1px solid #ececea;">
        <p style="margin: 0 0 12px 0; font-size: 14px; color: #374151;">
          Med vänliga hälsningar,<br>
          <strong>{app_name}</strong>
        </p>
        <p style="margin: 0; font-size: 12.5px; color: #9ca3af;">
          Du får det här mejlet eftersom det finns en bankkoppling i {app_name}{for_company}.
          Undrar du något? Mejla <a href="mailto:{support_email}" style="color: #6b7280;">{support_email}</a>.
        </p>
      </div>
    </div>
  </div>
</body>
</html>
"""  # noqa: E501


def generate_consent_expiry_email_text(data: ConsentExpiryEmailData) -> str:
  bank_name, renewal_url, company_name = data.bank_name, data.renewal_url, data.company_name
  branding = companies.get_branding()
  app_name, support_email = branding.app_name, branding.support_email

  text = ""
  if data.is_expired:
    text += "Bankkopplingen behöver förnyas\n\n"
    text += f"Banksamtycket för {bank_name} har löpt ut och den automatiska hämtningen av nya transaktioner är pausad.\n\n"
  else:
    text += f"Bankkopplingen löper ut om {_dagar(data.days_until_expiry)}\n\n"
    text += f"Banksamtycket för {bank_name} löper ut om {_dagar(data.days_until_expiry)}.\n\n"

  text += "Det här är väntat: av säkerhetsskäl gäller ett banksamtycke (PSD2) bara en begränsad tid, och därefter behöver det godkännas på nytt hos banken.\n\n"

  if data.is_expired:
    text += "Ingenting har försvunnit. Redan hämtade transaktioner och din bokföring påverkas inte, och när kopplingen är förnyad hämtas mellanliggande transaktioner ikapp.\n\n"  # noqa: E501
  else:
    text += "Förnya gärna i förväg så fortsätter transaktionerna att hämtas utan avbrott. Din bokföring påverkas inte.\n\n"

  text += f"Bank: {bank_name}\n"
  if company_name:
    text += f"Företag: {company_name}\n"
  text += f"\nFörnya bankkopplingen: {renewal_url}\n"
  text += "Du kan också logga in som vanligt och gå till Inställningar och sedan Bank.\n\n"
  text += "Med vänliga hälsningar,\n"
  text += f"{app_name}\n\n"
  for_company = f" för {company_name}" if company_name else ""
  text += f"Du får det här mejlet eftersom det finns en bankkoppling i {app_name}{for_company}. Undrar du något? Mejla {support_email}.\n"

  return text


def generate_consent_expiry_email_subject(data: ConsentExpiryEmailData) -> str:
  suffix = f" - {data.company_name}" if data.company_name else ""
  if data.is_expired:
    return f"Förnya bankkopplingen till {data.bank_name}{suffix}"
  return f"Bankkopplingen till {data.bank_name} löper ut om {_dagar(data.days_until_expiry)}{suffix}"
