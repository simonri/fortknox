"""The mail that confirms a filing (src/extensions/general/skatteverket/lib/kvittens-notification.ts).

Signing happens on Skatteverket's site and a cron often sees the kvittens long after the user closed the tab, so this mail is
the only confirmation they get. It carries the period and the kvittens number, never amounts.

Sent once: a notification_log row (type skv_kvittens, unique per user and reference) is claimed before the send and released
when the mail never went out. Best effort: a failure here never fails the reconciliation that saw the kvittens."""

import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.logger import create_logger
from api.mailer import service as mailer_service
from api.mailer.service import SendEmailOptions
from api.mailer.user_text import escape_html
from api.notifications import service as notifications
from api.skatteverket.token_store import written

log = create_logger("skv-kvittens-notification")

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class KvittensNotification:
  company_id: str
  # The token-owning user: the candidate recipient.
  user_id: str
  kind: Literal["vat", "agi"]
  # As shown, "2026-06" or "202606".
  period: str
  kvittensnummer: str
  # What the claim is on: a declaration id or a period key.
  reference_id: str


async def send_kvittens_notification(session: AsyncSession, notification: KvittensNotification) -> str | None:
  """Answers None when the mail went, else why it did not."""
  reference = _reference_uuid(notification.reference_id)
  claim = {"u": notification.user_id, "r": reference}
  try:
    email = mailer_service.get_email_service()
    if not email.is_configured():
      return "email_not_configured"

    # Only saves the work below; the claim is what enforces it.
    async with session.begin_nested():
      seen = await session.execute(
        text("SELECT 1 FROM notification_log WHERE user_id = :u AND notification_type = 'skv_kvittens' AND reference_id = :r LIMIT 1"), claim
      )
      already = seen.first() is not None
    if already:
      return "duplicate"

    recipient = await notifications.resolve_member_email(session, notification.company_id, notification.user_id)
    if not recipient:
      log.info("no authorised recipient for kvittens email", {"companyId": notification.company_id})
      return "no_recipient"

    async def take_claim() -> None:
      await session.execute(
        text("""
          INSERT INTO notification_log (user_id, company_id, notification_type, reference_id, days_before, delivery_status)
          VALUES (:u, :c, 'skv_kvittens', :r, 0, 'sent')
        """),
        {**claim, "c": notification.company_id},
      )

    try:
      await written(session, take_claim)
    except DBAPIError as e:
      if pg_error_code(e) == "23505":
        return "duplicate"
      # Without a claim a single delivery cannot be guaranteed: a later observation tries again.
      log.warn("kvittens claim insert failed", {**_context(notification), "error": pg_error_message(e)})
      return "claim_failed"

    try:
      result = await email.send_email(_mail(notification, recipient))
    except Exception:
      await _release_claim(session, claim)
      raise
    if not result.success:
      log.warn("kvittens email send failed", {"companyId": notification.company_id, "error": result.error})
      await _release_claim(session, claim)
      return "send_failed"
  except Exception as err:
    log.warn("kvittens notification failed", {**_context(notification), "error": str(err)})
    return "error"
  return None


def _context(notification: KvittensNotification) -> dict[str, str]:
  return {"companyId": notification.company_id, "referenceId": notification.reference_id}


def _mail(notification: KvittensNotification, recipient: str) -> SendEmailOptions:
  label = "Momsdeklarationen" if notification.kind == "vat" else "Arbetsgivardeklarationen"
  period, number = notification.period, notification.kvittensnummer
  return SendEmailOptions(
    to=recipient,
    subject=f"{label} för {period} är inlämnad",
    text="\n".join(
      [
        f"Din {label.lower()} för {period} har signerats och lämnats in hos Skatteverket.",
        "",
        f"Kvittensnummer: {number}",
        "",
        "Ingen åtgärd behövs. Kvittensen finns sparad i Fortknox.",
      ]
    ),
    html="".join(
      [
        f"<p>Din {label.lower()} för {escape_html(period)} har signerats och lämnats in hos Skatteverket.</p>",
        f"<p>Kvittensnummer: <strong>{escape_html(number)}</strong></p>",
        "<p>Ingen åtgärd behövs. Kvittensen finns sparad i Fortknox.</p>",
      ]
    ),
  )


def _reference_uuid(reference_id: str) -> str:
  """notification_log.reference_id is a uuid: a composite key (the VAT cron's) maps to a uuid-shaped SHA-256 digest, so the same
  kvittens always meets the same claim."""
  if _UUID.fullmatch(reference_id):
    return reference_id
  digest = hashlib.sha256(reference_id.encode()).hexdigest()
  return f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"


async def _release_claim(session: AsyncSession, claim: dict[str, str]) -> None:
  """Drop a claim whose mail never went out, so a later run can retry."""

  async def write() -> None:
    await session.execute(text("DELETE FROM notification_log WHERE user_id = :u AND notification_type = 'skv_kvittens' AND reference_id = :r"), claim)

  try:
    await written(session, write)
  except DBAPIError as e:
    # A stuck claim only suppresses the retry of this one mail.
    log.warn("failed to release kvittens claim", {"userId": claim["u"], "referenceUuid": claim["r"], "error": pg_error_message(e)})
