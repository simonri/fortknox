"""Community sharing mail; port of src/lib/email/community-templates.ts.

"Publicerad" goes to the author once the item's page is live on accounted.se, with one-click shares to LinkedIn and
X (the page has its own share card) and a link to make a post image with their photo (the page's #dela box). "Att
granska" goes to the reviewers when an item is shared. Titles and handles are written by users: escaped. Same calm
layout as the other notices, signed by the app, the destination of every button shown in plain text.
"""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

from api.companies import service as companies
from api.mailer.user_text import escape_html, sanitize_subject_line

_SERIF = "Georgia, 'Times New Roman', serif"
_SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"

type CommunityEmailKind = Literal["workflow", "rules", "analysis"]

_KIND_DEFINITE: dict[str, str] = {"workflow": "arbetsflödet", "rules": "kunskapen", "analysis": "analysen"}


def encode_uri_component(value: str) -> str:
  """encodeURIComponent: UTF-8 percent-encoding of everything but A-Z a-z 0-9 - _ . ! ~ * ' ( )."""
  return quote(value, safe="-_.!~*'()")


@dataclass(frozen=True, slots=True)
class PublishedEmailData:
  title: str
  handle: str
  page_url: str


@dataclass(frozen=True, slots=True)
class ShareLinks:
  linkedin: str
  x: str


def published_share_links(data: PublishedEmailData) -> ShareLinks:
  """The share text for X, in the author's voice. LinkedIn takes only the link and shows the page's card."""
  text = f'Jag har delat "{data.title}", en öppen instruktion för AI och bokföring i {companies.get_branding().app_name}.'
  return ShareLinks(
    linkedin=f"https://www.linkedin.com/sharing/share-offsite/?url={encode_uri_component(data.page_url)}",
    x=f"https://x.com/intent/post?text={encode_uri_component(text)}&url={encode_uri_component(data.page_url)}",
  )


def published_email_subject(data: PublishedEmailData) -> str:
  return sanitize_subject_line(f"{data.title} är publicerad")


def _layout(title: str, content: str, footer: str) -> str:
  app_name = companies.get_branding().app_name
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
      <div style="font-family: {_SERIF}; font-size: 19px; color: #111111; margin-bottom: 28px;">{app_name}</div>
      <h1 style="margin: 0 0 16px 0; font-family: {_SERIF}; font-size: 23px; font-weight: 400; color: #111111; line-height: 1.3;">{title}</h1>
      {content}
      <div style="padding-top: 20px; border-top: 1px solid #ececea;">
        <p style="margin: 0 0 12px 0; font-size: 14px; color: #374151;">Med vänliga hälsningar,<br><strong>{app_name}</strong></p>
        <p style="margin: 0; font-size: 12.5px; color: #9ca3af;">{footer}</p>
      </div>
    </div>
  </div>
</body>
</html>
"""  # noqa: E501


_PRIMARY = "display: inline-block; background: #1a1a1a; color: #ffffff; padding: 12px 26px; border-radius: 99px; text-decoration: none; font-weight: 500; font-size: 14px;"  # noqa: E501
_SECONDARY = "display: inline-block; background: #ffffff; color: #1a1a1a; border: 1px solid #d6d3cd; padding: 11px 25px; border-radius: 99px; text-decoration: none; font-weight: 500; font-size: 14px;"  # noqa: E501


def published_email_html(data: PublishedEmailData) -> str:
  app_name = companies.get_branding().app_name
  share = published_share_links(data)
  title = escape_html(data.title)
  handle = escape_html(data.handle)
  page = escape_html(data.page_url)
  content = f"""
      <p style="margin: 0 0 14px 0; font-size: 15px;"><strong>{title}</strong> är granskad och ligger nu öppet på accounted.se, delad av @{handle}. Alla kan använda den med sin egen AI.</p>
      <p style="margin: 0 0 24px 0; font-size: 15px;">Vill du dela den? Sidan har ett eget delningskort, så den syns snyggt på LinkedIn och X.</p>
      <div style="margin-bottom: 12px;">
        <a href="{escape_html(share.linkedin)}" style="{_PRIMARY} margin: 0 8px 8px 0;">Dela på LinkedIn</a>
        <a href="{escape_html(share.x)}" style="{_SECONDARY} margin: 0 8px 8px 0;">Dela på X</a>
      </div>
      <p style="margin: 0 0 32px 0; font-size: 14px; color: #6b7280;">Vill du lägga upp en bild med ditt foto? <a href="{page}#dela" style="color: #1a1a1a;">Gör den här</a>.</p>"""  # noqa: E501
  footer = f"Du får det här mejlet eftersom du delade en instruktion från {app_name}. Vill du ta tillbaka den? Öppna den under Instruktioner och välj Dra tillbaka."
  return _layout("Din instruktion är publicerad", content, footer)


def published_email_text(data: PublishedEmailData) -> str:
  app_name = companies.get_branding().app_name
  share = published_share_links(data)
  return "\n".join(
    [
      "Din instruktion är publicerad",
      "",
      f"{data.title} är granskad och ligger nu öppet på accounted.se, delad av @{data.handle}. Alla kan använda den med sin egen AI.",
      "",
      "Vill du dela den? Sidan har ett eget delningskort, så den syns snyggt på LinkedIn och X.",
      "",
      f"Dela på LinkedIn: {share.linkedin}",
      f"Dela på X: {share.x}",
      f"Gör en bild med ditt foto att lägga upp: {data.page_url}#dela",
      "",
      "Med vänliga hälsningar,",
      app_name,
      "",
      f"Du får det här mejlet eftersom du delade en instruktion från {app_name}. Vill du ta tillbaka den? Öppna den under Instruktioner och välj Dra tillbaka.",
    ]
  )


@dataclass(frozen=True, slots=True)
class ReviewRequestEmailData:
  title: str
  handle: str
  kind: CommunityEmailKind
  review_url: str


def review_request_email_subject(data: ReviewRequestEmailData) -> str:
  return sanitize_subject_line(f"Att granska: {data.title}")


def review_request_email_html(data: ReviewRequestEmailData) -> str:
  app_name = companies.get_branding().app_name
  review = escape_html(data.review_url)
  content = f"""
      <p style="margin: 0 0 24px 0; font-size: 15px;">@{escape_html(data.handle)} har delat {_KIND_DEFINITE[data.kind]} <strong>{escape_html(data.title)}</strong>. Den publiceras först när den är granskad.</p>
      <div style="margin-bottom: 12px;"><a href="{review}" style="{_PRIMARY}">Öppna granskningen</a></div>
      <p style="margin: 0 0 32px 0; font-size: 13px; color: #9ca3af;">Knappen leder till {review}.</p>"""  # noqa: E501
  return _layout("Ny instruktion att granska", content, f"Du får det här mejlet eftersom du granskar delade instruktioner i {app_name}.")


def review_request_email_text(data: ReviewRequestEmailData) -> str:
  app_name = companies.get_branding().app_name
  return "\n".join(
    [
      "Ny instruktion att granska",
      "",
      f"@{data.handle} har delat {_KIND_DEFINITE[data.kind]} {data.title}. Den publiceras först när den är granskad.",
      "",
      f"Öppna granskningen: {data.review_url}",
      "",
      f"Du får det här mejlet eftersom du granskar delade instruktioner i {app_name}.",
    ]
  )
