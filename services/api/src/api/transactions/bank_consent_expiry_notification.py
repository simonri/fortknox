"""The bank consent expiry mail (port of src/lib/bank-sync/consent-expiry-notification.ts, ported early by banking.api.01
from the Enable Banking extension, moved to core by banking.delta.08): the sync crons of both aggregators send it.

Sent to the connection's user when BANK_CONSENT_EXPIRY_EMAILS is exactly "true", at most once per 48 hours per
connection (bank_connections.last_expiry_notification_at), only when a mail service is configured. Never raises.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.branding_config import get_branding
from api.mailer.consent_notification_templates import (
  ConsentExpiryEmailData,
  generate_consent_expiry_email_html,
  generate_consent_expiry_email_subject,
  generate_consent_expiry_email_text,
)
from api.mailer.service import SendEmailOptions, get_email_service
from api.settings import settings

log = structlog.get_logger("bank-sync-cron")


def _as_datetime(value: Any) -> datetime | None:
  if value is None:
    return None
  if isinstance(value, datetime):
    return value if value.tzinfo else value.replace(tzinfo=UTC)
  parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
  return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def send_consent_expiry_notification(
  session: AsyncSession, connection: Mapping[str, Any], days_left: int | float, is_expired: bool, base_url: str, *, renewal_url: str | None = None
) -> None:
  """sendConsentExpiryNotification. `renewal_url`: where the mail's button leads; the bank settings page unless the caller
  has a deep link (Open Payments: the renew flow of this connection)."""
  try:
    if settings.BANK_CONSENT_EXPIRY_EMAILS != "true":
      return
    last_notified = _as_datetime(connection.get("last_expiry_notification_at"))
    if last_notified and (datetime.now(UTC) - last_notified).total_seconds() / 3600 < 48:
      return

    email_service = get_email_service()
    if not email_service.is_configured():
      return

    # Each read and the stamp run in their own savepoint: the TS's calls were independent PostgREST requests, so a
    # failed one must not leave the caller's transaction aborted (the cron commits per probed group).
    async with session.begin_nested():
      email = (await session.execute(text("SELECT email FROM users WHERE id = :u"), {"u": connection["user_id"]})).scalar_one_or_none()
    if not email:
      return
    async with session.begin_nested():
      company_name = (
        await session.execute(text("SELECT company_name FROM company_settings WHERE company_id = :c"), {"c": connection["company_id"]})
      ).scalar_one_or_none()

    data = ConsentExpiryEmailData(
      bank_name=connection["bank_name"],
      days_until_expiry=days_left,
      renewal_url=renewal_url if renewal_url is not None else f"{base_url}/settings/banking",
      company_name=company_name or "",
      is_expired=is_expired,
    )
    await email_service.send_email(
      SendEmailOptions(
        to=email,
        subject=generate_consent_expiry_email_subject(data),
        html=generate_consent_expiry_email_html(data),
        text=generate_consent_expiry_email_text(data),
        reply_to=get_branding().support_email,
      )
    )
    async with session.begin_nested():
      await session.execute(text("UPDATE bank_connections SET last_expiry_notification_at = now() WHERE id = :id"), {"id": connection["id"]})
  except Exception as error:
    log.error("[bank-sync-cron] failed to send consent expiry notification:", error=str(error))  # noqa: TRY400 - logged as the TS console.error did
