"""The failure mail of the automatic cloud backup (port of src/extensions/general/cloud-backup/lib/backup-alert.ts): sent
when a connection needs reconnecting, or after several failed nights. The caller keeps `last_alert_at` on the schedule.
Sending is a stub (PLAN 4.10) until import_export.api.05."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.backup.schedule import epoch_ms
from api.backup.types import CloudReauthReason
from api.common.port_stub import PortStub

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


async def send_backup_failure_alert(session: AsyncSession, given: BackupAlertInput) -> bool:
  """sendBackupFailureAlert: mail the member; whether it went out. Never raises once ported."""
  raise PortStub("src/extensions/general/cloud-backup/lib/backup-alert.ts:sendBackupFailureAlert")
