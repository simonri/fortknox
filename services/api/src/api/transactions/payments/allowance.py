"""The monthly cap on bank payments (src/lib/payments/allowance.ts): asking for more.

Ported early by banking.api.10: requestMoreBankPayments. The refusal at the cap (swedishMonthName, allowanceExceededMessage,
bankPaymentsAllowanceRefusal) comes with banking.api.13.
"""

import html
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.support import get_support_recipient_email
from api.companies import service as companies_service
from api.invoices.service import OperationOutcome
from api.mailer import service as email
from api.transactions.payments import usage as payments_usage

ALLOWANCE_REQUEST_WINDOW = timedelta(hours=24)
"""One open request per company per day: the operators answer by hand."""


@dataclass(frozen=True, slots=True)
class AllowanceActor:
  company_id: UUID
  user_id: UUID
  email: str | None
  log: Any


def _escape_html(value: str) -> str:
  return html.escape(value, quote=False).replace('"', "&quot;")


async def request_more_bank_payments(
  session: AsyncSession, actor: AllowanceActor, *, monthly_payments_wanted: int | None, message: str | None, now: datetime | None = None
) -> OperationOutcome:
  """Begär fler betalningar: stores the request and mails support with what an operator needs to decide (company, org
  number, who asked, this month's usage, the number wanted and the message): `{request_id, created_at}`. Refused while the
  company has an open request younger than a day. When the mail cannot be sent the row is removed again, so the person can
  try later instead of waiting on a request nobody saw."""
  pending = (
    (
      await session.execute(
        text("""
          SELECT id, created_at FROM bank_payment_allowance_requests
          WHERE company_id = :c AND handled_at IS NULL AND created_at >= :since ORDER BY created_at DESC LIMIT 1
        """),
        {"c": actor.company_id, "since": (now or datetime.now(UTC)) - ALLOWANCE_REQUEST_WINDOW},
      )
    )
    .mappings()
    .one_or_none()
  )
  if pending is not None:
    return OperationOutcome(ok=False, code="BANK_PAYMENTS_ALLOWANCE_REQUEST_OPEN", details={"requested_at": pg_row(pending)["created_at"]})

  email_service = email.get_email_service()
  if not email_service.is_configured():
    actor.log.warning("email service not configured: bank payment allowance request not sent")
    return OperationOutcome(ok=False, code="BANK_PAYMENTS_ALLOWANCE_REQUEST_NOT_SENT")

  usage = await payments_usage.get_bank_payments_usage(session, actor.company_id)
  company = (await session.execute(text("SELECT name, org_number FROM companies WHERE id = :c"), {"c": actor.company_id})).one_or_none()
  company_name = company.name if company is not None else None

  row = pg_row(
    (
      await session.execute(
        text("""
          INSERT INTO bank_payment_allowance_requests (company_id, requested_by, monthly_payments_wanted, message)
          VALUES (:c, :u, :n, :m) RETURNING id, created_at
        """),
        {"c": actor.company_id, "u": actor.user_id, "n": monthly_payments_wanted, "m": message},
      )
    )
    .mappings()
    .one()
  )

  lines = [
    ("Företag", company_name if company_name is not None else "(namn saknas)"),
    ("Organisationsnummer", company.org_number if company is not None and company.org_number is not None else "(saknas)"),
    ("Företags-id", str(actor.company_id)),
    ("Begärt av", actor.email if actor.email is not None else str(actor.user_id)),
    (f"Använt {usage['period']}", f"{usage['payments_sent']} av {usage['included_payments']}"),
    ("Önskat per månad", "(inte angivet)" if monthly_payments_wanted is None else str(monthly_payments_wanted)),
    ("Förfrågan", row["id"]),
  ]
  note = message or ""
  # While bank payments are billed per unit, the answer is to open the charge, not to raise the cap.
  footer = (
    (
      "Öppna styckavgiften för företaget och sätt handled_at på förfrågan: "
      + "insert into usage_consents (company_id, kind, unit_price_ore, included, accepted_by) values "
      + f"('{actor.company_id}', 'bank_payment', {usage['unit_price_ore']}, {usage['included_payments']}, '<din user id>');"
    )
    if usage["extra_offered"]
    else "Höj taket i company_bank_payment_allowances och sätt handled_at på förfrågan."
  )
  body_text = "\n".join(f"{label}: {value}" for label, value in lines) + (f"\n\nMeddelande:\n{note}" if note else "") + f"\n\n{footer}"
  body_html = (
    "".join(f"<p><strong>{_escape_html(label)}:</strong> {_escape_html(value)}</p>" for label, value in lines)
    + (f"<hr /><p><strong>Meddelande:</strong></p><p>{_escape_html(note).replace(chr(10), '<br />')}</p>" if note else "")
    + f"<hr /><p>{_escape_html(footer)}</p>"
  )

  result = await email_service.send_email(
    email.SendEmailOptions(
      to=get_support_recipient_email(),
      subject=(
        f"[{companies_service.get_branding().app_name.lower()} bankbetalningar] "
        + f"Fler betalningar: {company_name if company_name is not None else actor.company_id}"
      ),
      html=body_html,
      text=body_text,
      reply_to=actor.email,
    )
  )
  if not result.success:
    actor.log.error("bank payment allowance request mail failed", reason=result.error or "unknown", allowanceRequestId=row["id"])
    try:
      async with session.begin_nested():
        await session.execute(
          text("DELETE FROM bank_payment_allowance_requests WHERE id = :id AND company_id = :c"), {"id": UUID(row["id"]), "c": actor.company_id}
        )
    except Exception as e:
      actor.log.error("unsent bank payment allowance request could not be removed", reason=str(e), allowanceRequestId=row["id"])  # noqa: TRY400
    return OperationOutcome(ok=False, code="BANK_PAYMENTS_ALLOWANCE_REQUEST_NOT_SENT")
  actor.log.info("bank payment allowance request sent", allowanceRequestId=row["id"], messageId=result.message_id)
  return OperationOutcome(ok=True, data={"request_id": row["id"], "created_at": row["created_at"]}, created=True)
