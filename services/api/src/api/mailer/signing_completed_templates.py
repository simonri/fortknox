# ruff: noqa: E501 - mail HTML is kept on the lines Accounted wrote it on
"""The signed copy mail; port of src/lib/email/signing-completed-templates.ts."""

import re
from dataclasses import dataclass

from api.common.zod import js_trim
from api.companies import service as companies
from api.mailer.signing_mail_layout import (
  SIGNING_MAIL_SANS,
  C,
  document_card,
  escape_html,
  heading_block,
  logo_block,
  one_line,
  pages_label,
  paragraph,
  signing_mail_page,
)
from api.signing import format as signing_format
from api.signing.logo import MailLogo

# The template's name, as the send log speaks of it.
SIGNING_COMPLETED_TEMPLATE = "signing_completed"


@dataclass(frozen=True, slots=True)
class SigningCompletedSigner:
  # The name their BankID gave.
  name: str
  role: str | None
  # ISO instant they signed.
  signed_at: str


@dataclass(frozen=True, slots=True)
class SigningCompletedEmailData:
  # The company the document was signed for.
  company_name: str
  # The document's title as the sender named it.
  title: str
  # ISO instant the last signature landed.
  completed_at: str
  # Everyone who signed, in order.
  signers: list[SigningCompletedSigner]
  # The public page where anyone checks a copy against what was signed.
  verify_url: str
  # Pages in the original document, when known.
  page_count: int | None = None
  # The company logo; None draws the company's initials.
  logo: MailLogo | None = None
  # The platform the mail went out through: the brand's app name, else ours. None = platform default.
  platform_name: str | None = None


_HEADING = "Dokumentet är signerat av alla"
_ATTACHED = "Den signerade kopian är bifogad. Signeringsbeviset sist i dokumentet visar vem som skrev under, som vad och när."
_SCHEME = re.compile(r"^https?://")
_TRAILING_SLASH = re.compile(r"/\Z")


def _bare_url(url: str) -> str:
  """The verify URL as a reader types it: no scheme, no trailing slash."""
  return _TRAILING_SLASH.sub("", _SCHEME.sub("", url, count=1), count=1)


def _facts(data: SigningCompletedEmailData) -> list[str]:
  out: list[str] = []
  if data.page_count and data.page_count > 0:
    out.append(pages_label(data.page_count))
  out.append(f"{len(data.signers)} av {len(data.signers)} har signerat")
  out.append(f"slutfört {signing_format.format_signing_moment(data.completed_at)}")
  return out


def _signer_rows(signers: list[SigningCompletedSigner]) -> str:
  return "".join(
    f"""
          <tr>
            <td colspan="2" style="padding: 0 16px; font-family: {SIGNING_MAIL_SANS};">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width: 100%; border-top: 1px solid {C.hairline};">
                <tr>
                  <td valign="top" style="padding: 12px 12px 12px 0; font-size: 14px; line-height: 1.4; color: {C.ink};">{escape_html(s.name)}<br><span style="font-size: 13px; color: {C.muted};">{escape_html(s.role or "Undertecknare")}</span></td>
                  <td valign="top" align="right" style="padding: 12px 0; font-size: 13px; line-height: 1.4; color: {C.muted}; white-space: nowrap;">{escape_html(signing_format.format_signing_short_moment(s.signed_at))}<br>BankID</td>
                </tr>
              </table>
            </td>
          </tr>"""
    for s in signers
  )


def _footer(data: SigningCompletedEmailData) -> str:
  platform = data.platform_name if data.platform_name is not None else companies.get_branding().app_name
  return f"Skickat för {js_trim(data.company_name)} med {platform}."


def generate_signing_completed_email_subject(data: SigningCompletedEmailData) -> str:
  return one_line(f"Signerat: {data.title}")


def generate_signing_completed_email_html(data: SigningCompletedEmailData) -> str:
  """The signed copy goes to everyone who signed and to the sender: every signing service hands each party their
  copy. The PDF is attached (its Signeringsbevis page says who signed, as what and when); the evidence package never
  is, it carries every signer's full personnummer. The same look as the request mail. Swedish only, like the other
  signing mails."""
  verify_url = escape_html(data.verify_url)
  return signing_mail_page(
    title=escape_html(generate_signing_completed_email_subject(data)),
    preheader=escape_html("Den signerade kopian är bifogad."),
    blocks=[
      logo_block(data.company_name, data.logo),
      heading_block(_HEADING),
      document_card(data.title, _facts(data), _signer_rows(data.signers)),
      paragraph(escape_html(_ATTACHED)),
      paragraph(
        f'Vill någon kontrollera att en kopia är äkta kan den laddas upp på <a href="{verify_url}" style="color: {C.muted};">{escape_html(_bare_url(data.verify_url))}</a>.',
        "small",
      ),
    ],
    footer=escape_html(_footer(data)),
  )


def generate_signing_completed_email_text(data: SigningCompletedEmailData) -> str:
  return "\n".join(
    [
      f"{_HEADING}.",
      "",
      data.title,
      " · ".join(_facts(data)),
      "",
      *(f"- {s.name}{f', {s.role}' if s.role else ''} ({signing_format.format_signing_short_moment(s.signed_at)}, BankID)" for s in data.signers),
      "",
      _ATTACHED,
      "",
      f"Vill någon kontrollera att en kopia är äkta kan den laddas upp på {data.verify_url}.",
      "",
      _footer(data),
    ]
  )
