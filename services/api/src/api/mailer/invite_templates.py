"""Company and byrå-team invitation mail templates; port of src/lib/email/invite-templates.ts.

`app_name` is the brand override (WL-13): the app name of the brand of the company (or team) the invite concerns.
None means the platform default from get_branding(), which keeps unbranded companies byte-identical.
"""

from dataclasses import dataclass

from api.auth.invite_ttl import INVITE_TTL_HOURS
from api.companies import service as companies

# How long the link in the mail works, as the mail says it ("24 timmar"): read from the invitation lifetime itself,
# so the mail cannot promise more than `expires_at` grants.
INVITE_VALIDITY = f"{INVITE_TTL_HOURS} timmar"


@dataclass(frozen=True, slots=True)
class InviteEmailData:
  company_name: str
  inviter_email: str
  invite_url: str
  app_name: str | None = None


def _app_name(override: str | None) -> str:
  return override if override is not None else companies.get_branding().app_name


def generate_invite_email_subject(data: InviteEmailData) -> str:
  app_name = _app_name(data.app_name)
  return f"Du har bjudits in till {data.company_name} på {app_name.lower()}"


def generate_invite_email_html(data: InviteEmailData) -> str:
  company_name, inviter_email, invite_url = data.company_name, data.inviter_email, data.invite_url
  app_name = _app_name(data.app_name)

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Inbjudan till {company_name}</title>
</head>
<body style="margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333; background-color: #f5f5f5;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <!-- Header -->
      <div style="margin-bottom: 28px;">
        <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{app_name.upper()}</p>
        <h1 style="margin: 0 0 8px 0; font-size: 22px; font-weight: 600; color: #111;">
          Du har blivit inbjuden
        </h1>
        <p style="margin: 0; color: #666; font-size: 15px;">
          <strong>{inviter_email}</strong> har bjudit in dig till <strong>{company_name}</strong> på {app_name.lower()}.
        </p>
      </div>

      <!-- CTA -->
      <div style="margin: 28px 0;">
        <a href="{invite_url}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">
          Acceptera inbjudan
        </a>
      </div>

      <!-- Info -->
      <p style="margin: 0; color: #999; font-size: 13px;">
        Länken är giltig i {INVITE_VALIDITY}. Om du inte förväntade dig denna inbjudan kan du ignorera detta meddelande.
      </p>
    </div>
  </div>
</body>
</html>"""  # noqa: E501


def generate_invite_email_text(data: InviteEmailData) -> str:
  app_name = _app_name(data.app_name)
  return f"""Du har bjudits in till {data.company_name} på {app_name.lower()} av {data.inviter_email}.

Acceptera inbjudan: {data.invite_url}

Länken är giltig i {INVITE_VALIDITY}."""


# ── Team invite ──────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TeamInviteEmailData:
  inviter_email: str
  invite_url: str
  # The byrå team's brand app name; None = platform default (brandless teams byte-identical).
  app_name: str | None = None


def generate_team_invite_email_subject(app_name: str | None = None) -> str:
  # Branded byrå: the invite is to THE BYRÅ, by name and in its own casing, no platform wording. Brandless teams keep
  # the platform phrasing.
  if app_name:
    return f"Du har blivit inbjuden till {app_name}"
  return f"Du har bjudits in till ett team på {companies.get_branding().app_name.lower()}"


def generate_team_invite_email_html(data: TeamInviteEmailData) -> str:
  inviter_email, invite_url = data.inviter_email, data.invite_url
  app_name = _app_name(data.app_name)
  # Branded byrå: headline and body name the byrå itself; brandless teams keep the generic team wording.
  headline = f"Du har blivit inbjuden till {data.app_name}" if data.app_name else "Du har blivit inbjuden till ett team"
  body_line = (
    f"<strong>{inviter_email}</strong> har bjudit in dig till <strong>{data.app_name}</strong>. Du får tillgång till alla företag i teamet."
    if data.app_name
    else f"<strong>{inviter_email}</strong> har bjudit in dig som konsult. Du får tillgång till alla företag i teamet."
  )

  return f"""
<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Inbjudan till team</title>
</head>
<body style="margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; line-height: 1.6; color: #333; background-color: #f5f5f5;">
  <div style="max-width: 520px; margin: 0 auto; padding: 40px 20px;">
    <div style="background: #ffffff; border-radius: 12px; padding: 40px 32px; border: 1px solid #e5e5e5;">
      <!-- Header -->
      <div style="margin-bottom: 28px;">
        <p style="margin: 0 0 4px 0; font-size: 13px; color: #888; letter-spacing: 0.05em;">{app_name.upper()}</p>
        <h1 style="margin: 0 0 8px 0; font-size: 22px; font-weight: 600; color: #111;">
          {headline}
        </h1>
        <p style="margin: 0; color: #666; font-size: 15px;">
          {body_line}
        </p>
      </div>

      <!-- CTA -->
      <div style="margin: 28px 0;">
        <a href="{invite_url}" style="display: inline-block; background: #111; color: #fff; text-decoration: none; padding: 12px 28px; border-radius: 8px; font-size: 14px; font-weight: 500;">
          Acceptera inbjudan
        </a>
      </div>

      <!-- Info -->
      <p style="margin: 0; color: #999; font-size: 13px;">
        Länken är giltig i {INVITE_VALIDITY}. Om du inte förväntade dig denna inbjudan kan du ignorera detta meddelande.
      </p>
    </div>
  </div>
</body>
</html>"""  # noqa: E501


def generate_team_invite_email_text(data: TeamInviteEmailData) -> str:
  if data.app_name:
    return f"""Du har blivit inbjuden till {data.app_name} av {data.inviter_email}. Du får tillgång till alla företag i teamet.

Acceptera inbjudan: {data.invite_url}

Länken är giltig i {INVITE_VALIDITY}."""
  return f"""Du har bjudits in som konsult till ett team på {companies.get_branding().app_name.lower()} av {data.inviter_email}. Du får tillgång till alla företag i teamet.

Acceptera inbjudan: {data.invite_url}

Länken är giltig i {INVITE_VALIDITY}."""  # noqa: E501
