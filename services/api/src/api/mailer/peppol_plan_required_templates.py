# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The mail that Peppol needs a paid plan; port of src/lib/email/peppol-plan-required-templates.ts."""

from dataclasses import dataclass

from api.companies import service as companies
from api.mailer.attest_mail_layout import SANS
from api.mailer.user_text import escape_html, sanitize_subject_line

# The template's name, as the send log speaks of it.
PEPPOL_PLAN_REQUIRED_TEMPLATE = "peppol_plan_required"


@dataclass(frozen=True, slots=True)
class PeppolPlanRequiredEmailData:
  # The company that asked for Peppol.
  company_name: str
  # The billing page on the company's brand host.
  billing_url: str
  # Brand override: the app name of the company's brand. None = platform default.
  app_name: str | None = None


def generate_peppol_plan_required_email_subject() -> str:
  return sanitize_subject_line("Peppol kräver ett betalt abonnemang")


def _paragraphs(data: PeppolPlanRequiredEmailData) -> list[str]:
  app_name = data.app_name if data.app_name is not None else companies.get_branding().app_name
  return [
    f"Vi har tagit emot begäran om Peppol för {data.company_name}. Peppol ingår i de betalda abonnemangen, och {data.company_name} har inget betalt abonnemang just nu.",
    "Välj ett abonnemang, så slås Peppol på automatiskt. Ni behöver inte begära det igen.",
    f"Du får det här mejlet för att du begärde Peppol i {app_name}.",
  ]


def generate_peppol_plan_required_email_html(data: PeppolPlanRequiredEmailData) -> str:
  """Plain and short: what was asked, why it is not on, the one thing to do and the way there, with the URL in clear
  text beside the button. Swedish only, like the other mails a company's own people get about their account."""
  url = escape_html(data.billing_url)
  lead, step, why = (escape_html(p) for p in _paragraphs(data))
  return f"""<!DOCTYPE html>
<html lang="sv">
<body style="margin: 0; padding: 24px; font-family: {SANS}; color: #111; line-height: 1.5;">
  <div style="max-width: 560px; margin: 0 auto;">
    <h1 style="font-size: 20px; margin: 0 0 16px 0;">Peppol kräver ett betalt abonnemang</h1>
    <p style="margin: 0 0 16px 0;">{lead}</p>
    <p style="margin: 0 0 24px 0;">{step}</p>
    <p style="margin: 0 0 24px 0;">
      <a href="{url}" style="display: inline-block; padding: 10px 18px; background: #111; color: #fff; text-decoration: none; border-radius: 6px;">Välj abonnemang</a>
    </p>
    <p style="margin: 0 0 24px 0; color: #666; font-size: 13px;">{url}</p>
    <p style="margin: 0; color: #666; font-size: 13px;">{why}</p>
  </div>
</body>
</html>"""


def generate_peppol_plan_required_email_text(data: PeppolPlanRequiredEmailData) -> str:
  lead, step, why = _paragraphs(data)
  return "\n".join([lead, "", step, "", f"Välj abonnemang: {data.billing_url}", "", why])
