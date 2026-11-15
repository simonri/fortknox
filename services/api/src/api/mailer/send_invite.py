"""Company and byrå-team invitation mail; port of src/lib/email/send-company-invite.ts and send-team-invite.ts.

Shared by invite creation and re-send so the two paths cannot drift. A send failure never raises: the invitation
stays valid and the caller surfaces email_sent=False together with the link.
"""

from dataclasses import dataclass
from uuid import UUID

import structlog

from api.companies import service as companies
from api.logging import Logger
from api.mailer.brand_sender import get_base_url_for_brand, get_sender_for_brand, get_sender_for_company
from api.mailer.invite_templates import (
  InviteEmailData,
  TeamInviteEmailData,
  generate_invite_email_html,
  generate_invite_email_subject,
  generate_invite_email_text,
  generate_team_invite_email_html,
  generate_team_invite_email_subject,
  generate_team_invite_email_text,
)
from api.mailer.service import SendEmailOptions, get_email_service

_team_log: Logger = structlog.get_logger("team-invite-mail")


@dataclass(frozen=True, slots=True)
class InviteMailResult:
  # The accept link, always produced so the inviter can share it directly.
  invite_url: str
  # False when the service is unconfigured or the provider send failed.
  email_sent: bool


async def send_company_invite_mail(
  *, company_id: UUID | str, company_name: str | None, email: str, inviter_email: str, token: str, app_origin: str, log: Logger
) -> InviteMailResult:
  """Send a company invitation mail. Brand mail (WL-13): the sender identity and the accept link follow the brand of
  the company the invite concerns; a company without a brand uses the validated request origin (`app_origin`) and
  the platform sender."""
  sender = await get_sender_for_company(company_id)
  app_url = get_base_url_for_brand(sender.brand) if sender.brand is not None else app_origin
  invite_url = f"{app_url}/invite/{token}"

  email_sent = False
  email_service = get_email_service()
  if email_service.is_configured():
    data = InviteEmailData(
      company_name=company_name or "Företag",
      inviter_email=inviter_email,
      invite_url=invite_url,
      app_name=sender.brand.app_name if sender.brand is not None else None,
    )
    result = await email_service.send_email(
      SendEmailOptions(
        to=email,
        subject=generate_invite_email_subject(data),
        html=generate_invite_email_html(data),
        text=generate_invite_email_text(data),
        from_name=sender.from_name,
        from_address=sender.from_address,
        reply_to=sender.reply_to,
      )
    )
    if result.success:
      email_sent = True
      log.info("invite email sent", to=email, messageId=result.message_id)
    else:
      log.error("invite email send failed", error=result.error or "unknown", to=email)
  else:
    log.warning("email service not configured: invite email skipped", to=email)

  return InviteMailResult(invite_url=invite_url, email_sent=email_sent)


async def send_team_invite_mail(*, team_id: UUID | str, email: str, inviter_email: str, token: str) -> InviteMailResult:
  """Send a byrå-team invitation mail in the team's brand (WL-13): the sender identity of the team's brand and the
  accept link on the brand's home domain, canonical for brandless teams."""
  brand = await companies.resolve_brand_for_team(team_id)
  sender = get_sender_for_brand(brand)
  app_url = get_base_url_for_brand(brand)
  invite_url = f"{app_url}/invite/{token}"

  email_sent = False
  email_service = get_email_service()
  if email_service.is_configured():
    data = TeamInviteEmailData(
      inviter_email=inviter_email, invite_url=invite_url, app_name=sender.brand.app_name if sender.brand is not None else None
    )
    result = await email_service.send_email(
      SendEmailOptions(
        to=email,
        subject=generate_team_invite_email_subject(data.app_name),
        html=generate_team_invite_email_html(data),
        text=generate_team_invite_email_text(data),
        from_name=sender.from_name,
        from_address=sender.from_address,
        reply_to=sender.reply_to,
      )
    )
    if result.success:
      email_sent = True
      _team_log.info("team invite email sent", to=email, teamId=str(team_id), messageId=result.message_id)
    else:
      _team_log.error("team invite email send failed", error=result.error or "unknown", to=email, teamId=str(team_id))
  else:
    _team_log.warning("email service not configured: team invite email skipped", to=email, teamId=str(team_id))

  return InviteMailResult(invite_url=invite_url, email_sent=email_sent)
