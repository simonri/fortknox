# ruff: noqa: E501 - mail HTML is kept on the lines Accounted wrote it on
"""The one look of the signing mails; port of src/lib/email/signing-mail-layout.ts.

The request, its reminder and the signed copy: the company's logo or initials on top, a serif heading, a card for
the document, and a footer saying whom it was sent for and through which platform. Table markup with inline styles,
the way every mail client renders it; no web fonts, no SVG, no background images.
"""

import re
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from api.common.pdf.number_text import js_date_parse_ms
from api.common.swedish_months import SWEDISH_MONTH_NAMES
from api.common.zod import js_trim
from api.signing import logo as signing_logo


class _Colors:
  page = "#f6f4f0"
  ink = "#1c1b19"
  body = "#45433f"
  muted = "#6b6862"
  hairline = "#e5e2dc"
  tile = "#efece6"
  glyph = "#d9d5ce"


SIGNING_MAIL_COLORS = _Colors
C = _Colors
SIGNING_MAIL_SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
_SERIF = "Georgia, 'Times New Roman', Times, serif"
_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_NEWLINE = re.compile(r"\r\n|\r|\n")
_LINE_BREAKS = re.compile(r"\s*[\r\n]+\s*")


def escape_html(value: str) -> str:
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def escape_multiline(value: str) -> str:
  """Escaped, with the writer's line breaks kept."""
  return _NEWLINE.sub("<br>", escape_html(value))


def one_line(value: str) -> str:
  """A subject is one line, whatever the title holds."""
  return js_trim(_LINE_BREAKS.sub(" ", value))


def format_signing_deadline(iso: str) -> str:
  """The day and time a link runs out, Stockholm time: "5 november kl. 14:05"."""
  ms = js_date_parse_ms(iso)
  if ms is None:
    # Intl.DateTimeFormat#format throws on an Invalid Date.
    raise ValueError("Invalid time value")
  at = datetime.fromtimestamp(ms / 1000, UTC).astimezone(_STOCKHOLM)
  return f"{at.day} {SWEDISH_MONTH_NAMES[at.month - 1]} kl. {at.hour:02d}:{at.minute:02d}"


def pages_label(count: int) -> str:
  return f"{count} {'sida' if count == 1 else 'sidor'}"


def logo_block(company_name: str, logo: signing_logo.MailLogo | None) -> str:
  """The company's logo at its own aspect ratio, or its initials on a tile."""
  if logo:
    ratio = logo.width / logo.height
    radius = "border-radius: 10px; " if 0.8 < ratio < 1.25 else ""
    return f'<img src="{escape_html(logo.src)}" width="{logo.width}" height="{logo.height}" alt="{escape_html(company_name)}" style="display: block; width: {logo.width}px; height: {logo.height}px; {radius}border: 0; outline: none; text-decoration: none;">'
  return f'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td width="48" height="48" align="center" valign="middle" bgcolor="{C.tile}" style="width: 48px; height: 48px; border-radius: 10px; background-color: {C.tile}; font-family: {SIGNING_MAIL_SANS}; font-size: 17px; line-height: 48px; font-weight: 600; color: {C.body};">{escape_html(signing_logo.company_initials(company_name))}</td></tr></table>'


def heading_block(text: str) -> str:
  return f'<h1 style="margin: 0; font-family: {_SERIF}; font-weight: 400; font-size: 26px; line-height: 1.2; color: {C.ink};">{text}</h1>'


def _bar(width: int) -> str:
  return f'<div style="width: {width}px; height: 2px; line-height: 2px; font-size: 0; background-color: {C.glyph}; margin: 0 0 4px 0;">&nbsp;</div>'


def _document_glyph() -> str:
  """A document drawn in table cells: a sheet with a few text lines and "PDF"."""
  return f'<table role="presentation" width="38" cellpadding="0" cellspacing="0" border="0" bgcolor="#ffffff" style="width: 38px; border: 1px solid {C.glyph}; border-radius: 3px; border-collapse: separate; background-color: #ffffff;"><tr><td valign="top" style="height: 30px; padding: 8px 7px 0 7px;">{_bar(22)}{_bar(22)}{_bar(22)}{_bar(14)}</td></tr><tr><td style="padding: 0 0 5px 7px; font-family: {SIGNING_MAIL_SANS}; font-size: 7px; line-height: 8px; font-weight: 700; letter-spacing: 0.04em; color: {C.muted};">PDF</td></tr></table>'


def document_card(title: str, facts: list[str], rows: str = "") -> str:
  """The document card: the glyph, the title, a line of facts, and optional rows below a hairline."""
  fact_line = (
    f'<div style="padding-top: 4px; font-size: 13px; line-height: 1.45; color: {C.muted};">{" &middot; ".join(escape_html(f) for f in facts)}</div>'
    if len(facts) > 0
    else ""
  )
  return f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width: 100%; border: 1px solid {C.hairline}; border-radius: 8px; border-collapse: separate;">
          <tr>
            <td width="40" valign="middle" style="width: 40px; padding: 16px 0 16px 16px;">{_document_glyph()}</td>
            <td valign="middle" style="padding: 16px; font-family: {SIGNING_MAIL_SANS};">
              <div style="font-size: 15px; line-height: 1.35; font-weight: 600; color: {C.ink}; word-break: break-word;">{escape_html(title)}</div>
              {fact_line}
            </td>
          </tr>{rows}
        </table>"""


def button_block(label: str, href: str) -> str:
  """The one button: a filled pill that survives Outlook as a square."""
  return f'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td align="center" bgcolor="{C.ink}" style="border-radius: 99px; background-color: {C.ink};"><a href="{escape_html(href)}" target="_blank" style="display: inline-block; padding: 13px 24px; font-family: {SIGNING_MAIL_SANS}; font-size: 14px; line-height: 18px; font-weight: 600; color: #ffffff; text-decoration: none; border-radius: 99px;">{escape_html(label)}</a></td></tr></table>'


def paragraph(html: str, tone: Literal["body", "small"] = "body") -> str:
  return (
    f'<p style="margin: 0; font-size: 14px; line-height: 1.55; color: {C.body};">{html}</p>'
    if tone == "body"
    else f'<p style="margin: 0; font-size: 13px; line-height: 1.5; color: {C.muted};">{html}</p>'
  )


def signing_mail_page(*, title: str, preheader: str, blocks: list[str], footer: str) -> str:
  """The page: a hidden preview line, the card holding the blocks 24px apart, and the footer under it. Every argument
  is already escaped HTML."""
  last = len(blocks) - 1
  rows = "\n          ".join(
    f'<tr><td style="padding: 0 0 {0 if i == last else 24}px 0; font-family: {SIGNING_MAIL_SANS};">{block}</td></tr>' for i, block in enumerate(blocks)
  )
  return f"""<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="color-scheme" content="light">
  <meta name="supported-color-schemes" content="light">
  <title>{title}</title>
  <style>
    @media (max-width: 600px) {{ .signing-card {{ padding: 28px 24px !important; }} }}
  </style>
</head>
<body style="margin: 0; padding: 0; background-color: {C.page}; color: {C.ink}; font-family: {SIGNING_MAIL_SANS};">
  <div style="display: none; max-height: 0; overflow: hidden; opacity: 0; mso-hide: all; font-size: 1px; line-height: 1px; color: {C.page};">{preheader}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{C.page}" style="width: 100%; background-color: {C.page};">
    <tr>
      <td align="center" style="padding: 28px 12px;">
        <table role="presentation" width="560" cellpadding="0" cellspacing="0" border="0" style="width: 100%; max-width: 560px;">
          <tr>
            <td class="signing-card" bgcolor="#ffffff" style="background-color: #ffffff; border: 1px solid {C.hairline}; border-radius: 12px; padding: 36px 40px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width: 100%;">
          {rows}
              </table>
            </td>
          </tr>
          <tr>
            <td align="center" style="padding: 20px 24px 0 24px; font-family: {SIGNING_MAIL_SANS}; font-size: 12px; line-height: 1.5; color: {C.muted};">{footer}</td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
