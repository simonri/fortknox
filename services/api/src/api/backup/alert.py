"""The failure mail of the automatic cloud backup (port of src/extensions/general/cloud-backup/lib/backup-alert.ts): sent
when a connection needs reconnecting, or after several failed nights, since a backup that stops in silence is worse than
none. A manual sync never mails: the person is watching. The caller keeps `last_alert_at` on the schedule. The mail says the
company's name and the error, nothing from the books."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.backup.schedule import epoch_ms
from api.backup.types import CloudReauthReason
from api.common.logger import create_logger
from api.mailer.service import SendEmailOptions, get_email_service
from api.mailer.user_text import escape_html
from api.notifications import service as notifications_service

log = create_logger("cloud-backup-alert")

type BackupAlertKind = Literal["needs_reauth", "repeated_failures"]

# At most one mail per company and provider in this time.
ALERT_THROTTLE = timedelta(days=7)
ALERT_FAILURE_THRESHOLD = 3


def should_send_backup_alert(kind: BackupAlertKind, consecutive_failures: int, last_alert_at: str | None, now: datetime) -> bool:
  last = js_date_parse(last_alert_at) if last_alert_at else None
  if last is not None and epoch_ms(now) - last < ALERT_THROTTLE / timedelta(milliseconds=1):
    return False
  return kind == "needs_reauth" or consecutive_failures >= ALERT_FAILURE_THRESHOLD


@dataclass(frozen=True, slots=True)
class BackupAlertInput:
  company_id: UUID
  # The member who set the schedule up.
  user_id: UUID
  provider_label: str
  kind: BackupAlertKind
  consecutive_failures: int
  error_message: str | None
  # The app's address, for the reconnect link.
  origin: str
  reauth_reason: CloudReauthReason | None = None


def _content(given: BackupAlertInput, company: str) -> tuple[str, list[str]]:
  provider = given.provider_label
  if given.kind == "repeated_failures":
    return f"Säkerhetskopieringen till {provider} misslyckas", [
      f"Den automatiska säkerhetskopieringen för {company} till {provider} har misslyckats {given.consecutive_failures} nätter i rad.",
      *([f"Senaste fel: {given.error_message}"] if given.error_message else []),
      "Kontrollera anslutningen under Importera/Exportera.",
    ]
  subject = f"Säkerhetskopieringen till {provider} är pausad"
  paused = f"Den automatiska säkerhetskopieringen för {company} är pausad"
  if given.reauth_reason == "missing_scope":
    unticked = f"eftersom rutan för {provider} inte var ikryssad när kontot kopplades."
    return subject, [
      f"{paused}: vi har ingen behörighet att spara filer i ditt {provider}, {unticked}",
      # Reconnecting only helps when the box is ticked this time.
      f"Koppla om {provider} och kryssa i rutan för {provider} när Google frågar.",
    ]
  return subject, [
    f"{paused}: åtkomsten till ditt {provider}-konto har gått ut eller återkallats.",
    f"Koppla om {provider} för att återuppta säkerhetskopieringen.",
  ]


async def send_backup_failure_alert(session: AsyncSession, given: BackupAlertInput) -> bool:
  """sendBackupFailureAlert: mail the member; whether it went out. Never raises: a mail must not end the backup run."""
  about = {"companyId": str(given.company_id)}
  try:
    email = get_email_service()
    if not email.is_configured():
      return False
    recipient = await notifications_service.resolve_member_email(session, given.company_id, given.user_id)
    if not recipient:
      log.info("no authorised recipient for backup alert", about)
      return False
    company = await session.scalar(text("SELECT company_name FROM company_settings WHERE company_id = :c"), {"c": given.company_id})
    subject, paragraphs = _content(given, company or "ditt företag")
    link = f"{given.origin}/import#cloud-backup"
    result = await email.send_email(
      SendEmailOptions(
        to=recipient,
        subject=subject,
        text="\n\n".join([*paragraphs, "", link]),
        html="".join(f"<p>{escape_html(paragraph)}</p>" for paragraph in paragraphs) + f'<p><a href="{escape_html(link)}">Öppna säkerhetskopiering</a></p>',
      )
    )
    if not result.success:
      log.warn("backup alert send failed", {**about, "error": result.error})
    return result.success
  except Exception as err:
    log.warn("backup alert failed", {**about, "error": str(err)})
    return False
