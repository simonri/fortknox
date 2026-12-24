"""The mail when the bank did not carry out a payment (port of src/lib/payments/orders/outcome-notify.ts): rejected, or failed
(order_failed_payments says why it exists). Run by the status cron after each status sync, over the payments that ended so within
NOTIFY_WINDOW_HOURS: a payment the sync itself found rejected is mailed about in the same run, one found during a signing within the
next run (15 minutes).

Who: the people behind the payment, the one who created it, approved it, sent it for signing (payment_orders.user_id, approved_by,
submitted_by) and signed it with BankID (the signing's signer_user_id), less the person who was on screen when the bank answered (the
actor of the move to rejected or failed, payment_order_events): they saw it in the dialog. Only active members of the company with an
email address, and not someone who has switched mail off (notification_settings.email_enabled = false). There is no switch for this mail
alone: money that did not move is not a newsletter.

Once per person and payment: a notification_log claim (type payment_failed, unique per user and reference) is inserted as pending and
committed before the mail goes out, and only the run whose insert won sends. After the provider took the mail the claim says sent; when
the provider refused it (nothing went out) the claim is removed so the next run tries again; when nobody can tell whether it went out,
the claim stays, because a second mail is worse than none: the Att göra row still says it.

One mail per person and company per run, listing every payment of theirs that ended: a basket the bank refused as a whole is one mail.
Nothing is raised for one company or person: the status sync's result stands.
"""

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code
from api.common.zod import js_trim
from api.mailer import brand_sender
from api.mailer import service as mailer
from api.mailer.payment_failed_templates import (
  PAYMENT_FAILED_TEMPLATE,
  PaymentFailedEmailData,
  PaymentFailedEmailLine,
  generate_payment_failed_email_html,
  generate_payment_failed_email_subject,
  generate_payment_failed_email_text,
)
from api.mailer.service import EmailService, SendEmailOptions, SendEmailResult
from api.notifications import service as notifications
from api.parties.collation import sv_key
from api.transactions.bank_feed_cron import SessionFactory
from api.transactions.payments.order_failed_payment_reason import failed_payment_reason_text
from api.transactions.payments.order_failed_payment_texts_sv import SwedishBankPaymentsTexts
from api.transactions.payments.order_failed_payments import FAILED_PAYMENT_ORDER_STATUSES
from api.transactions.payments.order_page_path import PAYMENTS_PAGE_PATH

_PAYMENT_FAILED_NOTIFICATION_TYPE = "payment_failed"

NOTIFY_WINDOW_HOURS = 24
"""How far back an ended payment is mailed about: long enough for every retry of a refused send, short enough that a first run never
mails about old history."""

_ORDER_LIMIT = 100
"""Ended payments one run reads, oldest answer first. Far above the volume: 15 payments ended rejected or failed in all of October
2026."""

type _Order = dict[str, Any]
type _ByUser = dict[UUID, list[_Order]]


async def notify_failed_payments(sessions: SessionFactory, log: Any, now: datetime | None = None) -> dict[str, int]:
  """notifyFailedPayments: `considered`, payments that ended rejected or failed within the window; `mailed`, mails the provider took;
  `notified`, payments mailed about, counted once per person told; `claimRefused`, claims the database refused for another reason than
  a duplicate; `errors`, companies whose mails failed."""
  result = {"considered": 0, "mailed": 0, "notified": 0, "claimRefused": 0, "errors": 0}
  since = (now or datetime.now(UTC)) - timedelta(hours=NOTIFY_WINDOW_HOURS)
  async with sessions() as session:
    orders = await _ended_orders(session, since)
    result["considered"] = len(orders)
    if not orders:
      return result
    email = mailer.get_email_service()
    # Nothing is claimed without a way to send: a later run with one sends.
    if not email.is_configured():
      log.warning("email service not configured: payment failed mails skipped", template=PAYMENT_FAILED_TEMPLATE, payments=len(orders))
      return result
    by_company = await _people_to_tell(session, orders)

  for company_id, by_user in by_company.items():
    try:
      async with sessions() as session:
        await _mail_company(session, log, email, company_id, by_user, result)
    except Exception as e:
      result["errors"] += 1
      log.warning("payment failed mails not sent for one company", companyId=str(company_id), message=str(e))
  return result


async def _ended_orders(session: AsyncSession, since: datetime) -> list[_Order]:
  rows = await session.execute(
    text("""
      SELECT id, company_id, user_id, approved_by, submitted_by, batch_id, status, supplier_invoice_id, amount, currency,
             requested_execution_date::text AS requested_execution_date, payee_name, provider_error_code
        FROM payment_orders
       WHERE status = ANY(CAST(:statuses AS text[])) AND provider_status_at >= :since
       ORDER BY provider_status_at LIMIT :cap
    """),
    {"statuses": list(FAILED_PAYMENT_ORDER_STATUSES), "since": since, "cap": _ORDER_LIMIT},
  )
  return [dict(row) for row in rows.mappings()]


async def _people_to_tell(session: AsyncSession, orders: Sequence[_Order]) -> dict[UUID, _ByUser]:
  """Per company, who is still to be told about which payments."""
  ids = [order["id"] for order in orders]
  moves = await session.execute(
    text("""
      SELECT payment_order_id, actor_user_id FROM payment_order_events
       WHERE payment_order_id = ANY(:ids) AND to_status = ANY(CAST(:statuses AS text[])) AND actor_user_id IS NOT NULL
    """),
    {"ids": ids, "statuses": list(FAILED_PAYMENT_ORDER_STATUSES)},
  )
  # Who was on screen when the payment ended: they saw it there.
  watcher: dict[UUID, UUID] = {}
  for order_id, actor in moves.all():
    watcher.setdefault(order_id, actor)
  batches = await session.execute(
    text("SELECT id, signer_user_id FROM payment_order_batches WHERE id = ANY(:ids)"), {"ids": list({o["batch_id"] for o in orders if o["batch_id"]})}
  )
  signer_of: dict[UUID, UUID | None] = {batch.id: batch.signer_user_id for batch in batches}
  # Already told (the claim exists): the fast path; the claim insert is the guarantee.
  claims = await session.execute(
    text("SELECT user_id, reference_id FROM notification_log WHERE notification_type = :type AND reference_id = ANY(:ids)"),
    {"type": _PAYMENT_FAILED_NOTIFICATION_TYPE, "ids": ids},
  )
  told = {(user_id, reference_id) for user_id, reference_id in claims.all()}

  by_company: dict[UUID, _ByUser] = {}
  for order in orders:
    people = dict.fromkeys([order["user_id"], order["approved_by"], order["submitted_by"], signer_of.get(order["batch_id"])])
    for user_id in people:
      if user_id is None or user_id == watcher.get(order["id"]) or (user_id, order["id"]) in told:
        continue
      by_company.setdefault(order["company_id"], {}).setdefault(user_id, []).append(order)
  return by_company


async def _mail_off(session: AsyncSession, user_ids: list[UUID]) -> set[UUID]:
  rows = await session.execute(text("SELECT user_id FROM notification_settings WHERE user_id = ANY(:ids) AND email_enabled = false"), {"ids": user_ids})
  return set(rows.scalars())


async def _invoice_labels(session: AsyncSession, company_id: UUID, invoice_ids: list[UUID]) -> dict[UUID, str]:
  if not invoice_ids:
    return {}
  rows = await session.execute(
    text("SELECT id, supplier_invoice_number, arrival_number FROM supplier_invoices WHERE company_id = :c AND id = ANY(:ids)"),
    {"c": company_id, "ids": invoice_ids},
  )
  labels = {}
  for id_, number, arrival in rows.all():
    if name := js_trim(number or "") or (f"#{arrival}" if arrival is not None else None):
      labels[id_] = f"faktura {name}"
  return labels


async def _mail_company(session: AsyncSession, log: Any, email: EmailService, company_id: UUID, by_user: _ByUser, result: dict[str, int]) -> None:
  """The people of one company still to tell, and what about: one mail each."""
  user_ids = list(by_user)
  # Company mail goes to active members only, at their profile address.
  address_of = await notifications.resolve_member_emails(session, company_id, user_ids)
  async with session.begin_nested():
    mail_off = await _mail_off(session, user_ids)
    company_name = (await session.execute(text("SELECT name FROM companies WHERE id = :c"), {"c": company_id})).scalar_one_or_none()
    invoice_label = await _invoice_labels(
      session, company_id, list({o["supplier_invoice_id"] for ended in by_user.values() for o in ended if o["supplier_invoice_id"]})
    )
    payee_key = await sv_key((o["payee_name"] for ended in by_user.values() for o in ended), session)
  sender = await brand_sender.get_sender_for_company(company_id)
  texts = SwedishBankPaymentsTexts()

  for user_id, ended in by_user.items():
    address = address_of.get(str(user_id))
    if not address or user_id in mail_off:
      continue
    won = []
    for order in ended:
      claim = await _claim_notice(session, company_id, user_id, order["id"])
      if claim == "won":
        won.append(order)
      elif claim == "refused":
        result["claimRefused"] += 1
    if not won:
      continue
    # The claims stand before the mail goes out: another run finds them, whatever becomes of this one.
    await session.commit()

    won.sort(key=lambda o: (o["requested_execution_date"], payee_key(o["payee_name"])))
    data = PaymentFailedEmailData(
      company_name=js_trim(company_name or "") or "Företaget",
      payments=[
        PaymentFailedEmailLine(
          payee=order["payee_name"],
          invoice_label=invoice_label.get(order["supplier_invoice_id"]),
          amount=order["amount"],
          currency=order["currency"],
          execution_date=order["requested_execution_date"],
          reason=failed_payment_reason_text(texts, "rejected" if order["status"] == "rejected" else "failed", order["provider_error_code"]),
        )
        for order in won
      ],
      payments_url=f"{brand_sender.get_base_url_for_brand(sender.brand)}{PAYMENTS_PAGE_PATH}",
      app_name=sender.brand.app_name if sender.brand else None,
    )
    order_ids = [order["id"] for order in won]
    key = hashlib.sha256(f"{user_id}:{','.join(str(id_) for id_ in order_ids)}".encode()).hexdigest()
    try:
      sent = await email.send_email(
        SendEmailOptions(
          to=address,
          subject=generate_payment_failed_email_subject(data),
          html=generate_payment_failed_email_html(data),
          text=generate_payment_failed_email_text(data),
          from_name=sender.from_name,
          from_address=sender.from_address,
          reply_to=sender.reply_to,
          idempotency_key=f"{PAYMENT_FAILED_TEMPLATE}:{key}",
        )
      )
    except Exception as e:
      sent = SendEmailResult(success=False, error=str(e))
    if sent.success:
      result["mailed"] += 1
      result["notified"] += len(won)
      await _settle_claims(session, user_id, order_ids, "sent", log)
      # The address is the recipient's: not logged.
      log.info("payment failed mail sent", template=PAYMENT_FAILED_TEMPLATE, companyId=str(company_id), payments=len(won), messageId=sent.message_id)
    elif sent.outcome_unknown is False:
      # Refused by the provider: nothing went out, so the next run tries again.
      await _settle_claims(session, user_id, order_ids, "release", log)
      log.warning("payment failed mail refused by the provider", template=PAYMENT_FAILED_TEMPLATE, companyId=str(company_id), error=sent.error)
    else:
      # It may have gone out: the claim stays (never twice), marked failed for whoever looks.
      await _settle_claims(session, user_id, order_ids, "failed", log)
      log.error("payment failed mail outcome unknown", template=PAYMENT_FAILED_TEMPLATE, companyId=str(company_id), error=sent.error or "unknown")


async def _claim_notice(session: AsyncSession, company_id: UUID, user_id: UUID, order_id: UUID) -> Literal["won", "taken", "refused"]:
  """Claim telling one person about one payment. 'won': this run sends; 'taken': another run did (unique violation); 'refused': the
  database said no for another reason, so nothing is sent."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO notification_log (user_id, company_id, notification_type, reference_id, days_before, delivery_status)
          VALUES (:u, :c, :type, :id, 0, 'pending')
        """),
        {"u": user_id, "c": company_id, "type": _PAYMENT_FAILED_NOTIFICATION_TYPE, "id": order_id},
      )
  except DBAPIError as e:
    return "taken" if pg_error_code(e) == "23505" else "refused"
  return "won"


async def _settle_claims(session: AsyncSession, user_id: UUID, order_ids: list[UUID], outcome: Literal["sent", "failed", "release"], log: Any) -> None:
  """Mark the claims of one mail sent or failed, or remove them so a later run sends. Never raises."""
  statement = "DELETE FROM notification_log" if outcome == "release" else "UPDATE notification_log SET delivery_status = CAST(:outcome AS text), sent_at = :now"
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"{statement} WHERE user_id = :u AND notification_type = :type AND reference_id = ANY(:ids)"),
        {
          "u": user_id,
          "type": _PAYMENT_FAILED_NOTIFICATION_TYPE,
          "ids": order_ids,
          **({} if outcome == "release" else {"outcome": outcome, "now": datetime.now(UTC)}),
        },
      )
    await session.commit()
  except Exception as e:
    # A claim left pending only stops a retry of this one mail.
    log.warning("payment failed mail claims not settled", outcome=outcome, payments=len(order_ids), message=str(e))
