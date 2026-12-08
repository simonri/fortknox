"""The signing request mail and its reminder; port of src/lib/email/signing-request-templates.ts."""

from collections.abc import Callable
from dataclasses import dataclass

from api.common.zod import js_trim
from api.companies import service as companies
from api.mailer.signing_mail_layout import (
  button_block,
  document_card,
  escape_html,
  escape_multiline,
  format_signing_deadline,
  heading_block,
  logo_block,
  one_line,
  pages_label,
  paragraph,
  signing_mail_page,
)
from api.signing.logo import MailLogo

# The template's name, as the send log speaks of it.
SIGNING_REQUEST_TEMPLATE = "signing_request"


@dataclass(frozen=True, slots=True)
class SigningRequestEmailData:
  # The company the document is signed for.
  company_name: str
  # Who asks: the sender's name, or the company's own.
  requester: str
  # The document's title as the sender named it.
  title: str
  signing_url: str
  # ISO instant the link runs out.
  expires_at: str
  # The sender's message to the signer, when they wrote one.
  message: str | None = None
  # A reminder of a request the signer already got.
  reminder: bool = False
  # Pages in the document, when known when the mail goes out.
  page_count: int | None = None
  # How many are asked to sign, when known.
  signer_count: int | None = None
  # The company logo; None draws the company's initials.
  logo: MailLogo | None = None
  # The platform the mail went out through: the brand's app name, else ours. None = platform default.
  platform_name: str | None = None


_SMALL_PRINT = "Du läser dokumentet och signerar med BankID. Inget är signerat förrän du godkänner i BankID-appen."


def _who_asks(data: SigningRequestEmailData) -> tuple[str | None, str]:
  """The requester and the company, or the company alone when the company asks itself."""
  requester = js_trim(data.requester)
  company = js_trim(data.company_name)
  return (requester if requester and requester.lower() != company.lower() else None), company


def _heading(data: SigningRequestEmailData, wrap: Callable[[str], str]) -> str:
  requester, company = _who_asks(data)
  who = f"{wrap(requester)} på {wrap(company)}" if requester else wrap(company)
  return f"{who} väntar på din underskrift" if data.reminder else f"{who} ber dig signera ett dokument"


def _facts(data: SigningRequestEmailData) -> list[str]:
  out: list[str] = []
  if data.page_count and data.page_count > 0:
    out.append(pages_label(data.page_count))
  if data.signer_count and data.signer_count > 0:
    out.append(f"{data.signer_count} undertecknare")
  out.append(f"gäller till {format_signing_deadline(data.expires_at)}")
  return out


def _footer(data: SigningRequestEmailData) -> str:
  platform = data.platform_name if data.platform_name is not None else companies.get_branding().app_name
  return f"Skickat för {js_trim(data.company_name)} med {platform}. Länken är personlig, vidarebefordra inte mejlet."


def _message(data: SigningRequestEmailData) -> str:
  return js_trim(data.message) if data.message is not None else ""


def generate_signing_request_email_subject(data: SigningRequestEmailData) -> str:
  return one_line(f"Signera: {data.title}{' (påminnelse)' if data.reminder else ''}")


def generate_signing_request_email_html(data: SigningRequestEmailData) -> str:
  """Who asks, the document as a card (pages, signers, when the link runs out), the sender's message as a quote, one
  button and one line on what happens next. The signer may be anyone the company deals with, so Swedish only, like
  the other signing mails."""
  message = _message(data)
  blocks = [
    logo_block(data.company_name, data.logo),
    heading_block(_heading(data, escape_html)),
    document_card(data.title, _facts(data)),
    *([paragraph(f"&rdquo;{escape_multiline(message)}&rdquo;")] if message else []),
    button_block("Läs och signera", data.signing_url),
    paragraph(escape_html(_SMALL_PRINT), "small"),
  ]
  return signing_mail_page(
    title=escape_html(generate_signing_request_email_subject(data)),
    preheader=escape_html(f"Läs och signera med BankID. Länken gäller till {format_signing_deadline(data.expires_at)}."),
    blocks=blocks,
    footer=escape_html(_footer(data)),
  )


def generate_signing_request_email_text(data: SigningRequestEmailData) -> str:
  lines = [f"{_heading(data, lambda v: v)}.", "", data.title, " · ".join(_facts(data))]
  message = _message(data)
  if message:
    lines.extend(["", f"”{message}”"])
  lines.extend(["", f"Läs och signera: {data.signing_url}", "", _SMALL_PRINT, "", _footer(data)])
  return "\n".join(lines)
