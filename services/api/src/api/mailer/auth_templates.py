"""Auth mail templates (WL-05, WL-13); port of src/lib/email/auth-templates.ts.

Swedish-only, like the other user-facing mail templates in api.mailer: these are transactional mails, not UI
chrome, so they deliberately do not go through the message catalogs. `app_name` carries the brand of the requesting
host; the platform name renders canonical mail.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from api.mailer.user_text import escape_html, sanitize_subject_line

type AuthEmailActionType = Literal[
  "signup", "recovery", "magiclink", "invite", "email_change", "email_change_current", "reauthentication", "bankid_signup"
]


@dataclass(frozen=True, slots=True)
class _AuthEmailContent:
  subject: str
  heading: str
  body: Callable[[str], str]
  cta: str


_CONTENT: dict[str, _AuthEmailContent] = {
  "signup": _AuthEmailContent(
    subject="Bekräfta din e-postadress",
    heading="Bekräfta din e-postadress",
    body=lambda app_name: f"Klicka på knappen nedan för att bekräfta din e-postadress och slutföra din registrering hos {app_name}.",
    cta="Bekräfta e-postadress",
  ),
  "recovery": _AuthEmailContent(
    subject="Återställ ditt lösenord",
    heading="Återställ ditt lösenord",
    body=lambda app_name: (
      f"Vi har tagit emot en begäran om att återställa lösenordet för ditt konto hos {app_name}. Klicka på knappen nedan för att välja ett nytt lösenord."
    ),
    cta="Återställ lösenord",
  ),
  "magiclink": _AuthEmailContent(
    subject="Din inloggningslänk",
    heading="Logga in",
    body=lambda app_name: f"Klicka på knappen nedan för att logga in hos {app_name}.",
    cta="Logga in",
  ),
  "invite": _AuthEmailContent(
    subject="Du har blivit inbjuden",
    heading="Du har blivit inbjuden",
    body=lambda app_name: f"Du har blivit inbjuden till {app_name}. Klicka på knappen nedan för att skapa ditt konto.",
    cta="Acceptera inbjudan",
  ),
  "email_change": _AuthEmailContent(
    subject="Bekräfta din nya e-postadress",
    heading="Bekräfta din nya e-postadress",
    body=lambda app_name: (
      f"Klicka på knappen nedan för att bekräfta din nya e-postadress hos {app_name}. Av säkerhetsskäl skickas två mail, ett till din nya adress och ett till din nuvarande. Bytet slutförs först när du klickat på länken i båda."  # noqa: E501
    ),
    cta="Bekräfta ny e-postadress",
  ),
  "email_change_current": _AuthEmailContent(
    subject="Godkänn ändrad e-postadress",
    heading="Godkänn ändrad e-postadress",
    body=lambda app_name: (
      f"En ändring av e-postadressen för ditt konto hos {app_name} har begärts. Klicka på knappen nedan för att godkänna ändringen från din nuvarande adress. Av säkerhetsskäl skickas två mail, ett till din nuvarande adress och ett till din nya. Bytet slutförs först när du klickat på länken i båda."  # noqa: E501
    ),
    cta="Godkänn ändringen",
  ),
  "reauthentication": _AuthEmailContent(
    subject="Din verifieringskod",
    heading="Din verifieringskod",
    body=lambda app_name: f"Ange koden nedan för att bekräfta din identitet hos {app_name}.",
    cta="",
  ),
  # Sent by the BankID signup to the address the person typed, and again when a still-unconfirmed identity tries to
  # log in. The copy says plainly that the account was opened with BankID and that ignoring the mail leaves it
  # inactive, so a stranger whose address was typed by mistake (or on purpose) is not nudged into activating
  # someone else's BankID login.
  "bankid_signup": _AuthEmailContent(
    subject="Bekräfta din e-postadress",
    heading="Bekräfta din e-postadress",
    body=lambda app_name: (
      f"Ett konto hos {app_name} har skapats med BankID och den här e-postadressen. Klicka på knappen nedan för att bekräfta att adressen är din och aktivera kontot. Om det inte var du som skapade kontot kan du bortse från det här meddelandet: kontot förblir inaktivt och kan inte användas för att logga in."  # noqa: E501
    ),
    cta="Bekräfta e-postadress",
  ),
}

# Availability first: an action type this module does not know still produces a usable mail with the verify link
# rather than dropping the send.
_FALLBACK_CONTENT = _AuthEmailContent(
  subject="Bekräfta din åtgärd",
  heading="Bekräfta din åtgärd",
  body=lambda app_name: f"Klicka på knappen nedan för att fortsätta hos {app_name}.",
  cta="Fortsätt",
)

_IGNORE_NOTE = "Om du inte begärde detta kan du bortse från det här meddelandet."


@dataclass(frozen=True, slots=True)
class AuthEmail:
  subject: str
  html: str
  text: str


def build_auth_email(*, action_type: str, app_name: str, action_url: str | None = None, otp_code: str | None = None) -> AuthEmail:
  """`action_url` is the verify URL on the originating host (token_hash flow); `otp_code` the one-time code of a
  reauthentication mail (no link)."""
  content = _CONTENT.get(action_type, _FALLBACK_CONTENT)
  safe_app_name = escape_html(app_name)
  body = content.body(app_name)

  if otp_code:
    action = f"""
      <div style="margin: 28px 0;">
        <span style="display: inline-block; background: #f5f5f5; border: 1px solid #e5e5e5; border-radius: 8px; padding: 12px 28px; font-size: 22px; font-weight: 600; letter-spacing: 0.3em; color: #111;">{escape_html(otp_code)}</span>
      </div>"""  # noqa: E501
  elif action_url:
    action = f"""
      <div style="margin: 28px 0;">
        <a href="{escape_html(action_url)}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">
          {escape_html(content.cta)}
        </a>
      </div>"""  # noqa: E501
  else:
    action = ""

  # The app name is escaped first and upper-cased after, as the TS does ("&lt;" becomes "&LT;").
  html = f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escape_html(content.subject)}</title>
</head>
<body style="margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333; background-color: #f5f5f5;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <!-- Header -->
      <div style="margin-bottom: 28px;">
        <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{safe_app_name.upper()}</p>
        <h1 style="margin: 0 0 8px 0; font-size: 22px; font-weight: 600; color: #111;">
          {escape_html(content.heading)}
        </h1>
        <p style="margin: 0; color: #666; font-size: 15px;">
          {escape_html(body)}
        </p>
      </div>
{action}
      <!-- Info -->
      <p style="margin: 0; color: #999; font-size: 13px;">
        {_IGNORE_NOTE}
      </p>
    </div>
  </div>
</body>
</html>"""  # noqa: E501

  text = f"{content.heading}\n\n{body}\n\n"
  if otp_code:
    text += f"Kod: {otp_code}\n\n"
  elif action_url:
    text += f"{content.cta}: {action_url}\n\n"
  text += _IGNORE_NOTE

  return AuthEmail(subject=sanitize_subject_line(content.subject), html=html, text=text)
