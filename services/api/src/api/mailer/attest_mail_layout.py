# ruff: noqa: E501 - mail HTML and copy are kept on the lines Accounted wrote them on
"""The one look of the attest mails that list invoices; port of src/lib/email/attest-mail-layout.ts.

The batched request and reminder, the answer back to the registrant, the overdue and blocked notices: the brand's
name on top, a heading, the body, one button and a quiet footer. Inline styles, the way every mail client renders
them.
"""

from dataclasses import dataclass

from api.companies import service as companies

SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"


def escape_html(value: str) -> str:
  return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def attest_mail_paragraph(text: str) -> str:
  """A paragraph of plain text, escaped."""
  return f'<p style="margin: 0 0 16px 0; font-size: 15px;">{escape_html(text)}</p>'


def attest_mail_list(items_html: list[str]) -> str:
  """Invoices as a bulleted list; each item is HTML the caller escaped."""
  items = "".join(f'<li style="margin: 0 0 6px 0;">{item}</li>' for item in items_html)
  return f'<ul style="margin: 0 0 16px 0; padding-left: 20px; font-size: 15px;">{items}</ul>'


@dataclass(frozen=True, slots=True)
class AttestMailButton:
  label: str
  url: str


def attest_mail_html(*, title: str, body_html: str, button: AttestMailButton, footer: str, show_url: bool = False, app_name: str | None = None) -> str:
  """`title` is the heading and the document title (plain text); `body_html` the HTML the caller escaped; `show_url`
  shows the button's URL in clear text below it (so the mail does not pattern-match phishing); `app_name` the brand
  override (WL-13), None = platform default."""
  name = app_name if app_name is not None else companies.get_branding().app_name
  escaped_title = escape_html(title)
  url = escape_html(button.url)
  clear_url = (
    f'<p style="margin: 0 0 16px 0; font-size: 13px; color: #666; word-break: break-all;">Länken går till: <a href="{url}" style="color: #666;">{url}</a></p>'
    if show_url
    else ""
  )
  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escaped_title}</title>
</head>
<body style="margin: 0; padding: 0; font-family: {SANS}; line-height: 1.6; color: #374151; background-color: #f5f4f1;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{escape_html(name.upper())}</p>
      <h1 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #111;">{escaped_title}</h1>
      {body_html}
      <div style="margin: 28px 0;">
        <a href="{url}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">{escape_html(button.label)}</a>
      </div>
      {clear_url}
      <p style="margin: 0; font-size: 13px; color: #999;">{escape_html(footer)}</p>
    </div>
  </div>
</body>
</html>"""
