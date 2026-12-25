"""The hard monthly cap on bank payments (src/lib/payments/allowance.ts): a signing that would take the month past the company's
allowance is refused before anything is sent to the provider, and a person can ask for more. Once payments above the allowance
are offered at the unit price (usage.bank_payments_billed), the refusal says so and points to Begär fler; once an operator opens
the charge for the company the cap is the safety ceiling and the allowance is what the month includes.

The cap is read where the counter is (usage.py). Payment files never come here: they do not go through the provider.
"""

import html
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.billing import service as billing_service
from api.bookkeeping.rows import pg_row
from api.common.support import get_support_recipient_email
from api.companies import service as companies_service
from api.invoices.service import OperationOutcome
from api.mailer import service as email
from api.transactions.payments import usage as payments_usage

_SV_MONTHS = ("januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december")


@dataclass(frozen=True, slots=True)
class BankPaymentsAllowanceDetails:
  """What a refused signing carries, for the person's screen and for agents."""

  period: str
  """YYYY-MM in Stockholm time."""
  used: int
  """Payments that reached the provider this month, outside this signing."""
  included: int
  cap: int
  """The hard stop: included, or the safety ceiling once extra payments are accepted."""
  extra_offered: bool
  """Whether payments above `included` can be asked for at unit_price_ore."""
  billed: bool
  """Whether the charge is open for the company: payments above `included` are then billed instead of refused."""
  subscription_required: bool
  """Whether more would be offered with a subscription of its own: the company has none."""
  subscription_starting: bool
  """Whether more will be offered once the company's subscription, started during the trial, has its first charge."""
  unit_price_ore: int
  """Öre exkl. moms per payment above `included`."""
  remaining: int
  """What this month still takes, up to the cap."""
  requested: int
  """The payments of this signing."""


def swedish_month_name(period: str) -> str:
  """ "oktober" for 2026-10: the month as the refusal names it."""
  month = period[5:7]
  return _SV_MONTHS[int(month) - 1] if month.isdecimal() and 1 <= int(month) <= 12 else period


def allowance_exceeded_message(details: BankPaymentsAllowanceDetails) -> str:
  """The Swedish refusal, composed with the numbers (thrown_message_sv on the code)."""
  month = swedish_month_name(details.period)
  choose = f"Välj högst {details.remaining} {'betalning' if details.remaining == 1 else 'betalningar'}"
  spent = details.remaining <= 0
  used = f"Ni har använt {details.used} av {details.included} betalningar som ingår i {month}."
  price = f"Fler kostar {billing_service.format_ore(details.unit_price_ore)} st"
  where = "under Inställningar, Kopplingar, Betalningar via banken"
  if details.subscription_starting:
    head = f"{used} {price} och går att begära efter abonnemangets första dragning."
    return head if spent else f"{head} {choose}."
  if details.subscription_required:
    head = f"{used} {price} och kräver ett abonnemang."
    return f"{head} Starta det under Inställningar, Abonnemang." if spent else f"{head} {choose}, eller starta ett abonnemang under Inställningar, Abonnemang."
  if details.extra_offered and not details.billed:
    head = f"{used} {price}."
    return f"{head} Begär fler {where}, så öppnar vi." if spent else f"{head} {choose}, eller begär fler {where}, så öppnar vi."
  head = f"Ni har skickat {details.used} betalningar i {month}, och taket är {details.cap} i månaden." if details.billed else used
  return f"{head} Begär fler {where}." if spent else f"{head} {choose}, eller begär fler {where}."


async def bank_payments_allowance_refusal(
  session: AsyncSession, company_id: UUID, order_ids: Iterable[UUID | str], period: str | None = None
) -> OperationOutcome | None:
  """The refusal for a signing that would take the month past the allowance, or None when it fits. `order_ids` are the orders the
  signing sends: an order of it that already reached the provider this month (a restart, whose payment waits at the bank
  unsigned) is counted once, as part of this signing, never twice. A signing at the cap exactly passes.

  Read before the claim and outside it: two signings started at the same moment can each see room and together pass the cap by a
  few payments. Accepted for a beta cap; the counter then shows extra_payments."""
  month = await payments_usage.read_bank_payments_month(session, company_id, period)
  mine = {str(order_id) for order_id in order_ids}
  used = sum(1 for row in month.sent if row.id not in mine)
  requested = len(mine)
  cap = month.cap_payments
  if used + requested <= cap:
    return None
  details = BankPaymentsAllowanceDetails(
    period=month.period,
    used=used,
    included=month.included_payments,
    cap=cap,
    extra_offered=month.extra_offered,
    billed=month.billed_above_included,
    subscription_required=month.subscription_required,
    subscription_starting=month.subscription_starting,
    unit_price_ore=billing_service.USAGE_PRICES["bank_payment"].unit_price_ore or 0,
    remaining=max(0, cap - used),
    requested=requested,
  )
  return OperationOutcome(ok=False, code="BANK_PAYMENTS_ALLOWANCE_EXCEEDED", details=asdict(details), message_sv=allowance_exceeded_message(details))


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
