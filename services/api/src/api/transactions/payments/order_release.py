"""Letting go of an order the bank holds nothing for, after cancelling its payment at the bank when there is one (port of
src/lib/payments/orders/release.ts, with the release_payment_order RPC). Shared by signing (a signing that cannot go on or whose BankID
ended unsigned, a restart that finds a payment gone) and the status sync (a signing nobody finished, an invoice that closed while its
payment waited unsigned).

The rules (the payment_orders migration, rules 2 and 5):
  - Only a confirmed cancel counts (PaymentCancelResult 'cancelled').
  - The confirmed cancel and the release are written together, by release_payment_order, so neither is ever kept without the other.
  - An order whose invoice no longer needs paying is cancelled, not approved again.
  - Before any bank call the order is read again: one that moved on since the caller saw it (signed meanwhile, moved to another signing)
    is left alone.
"""

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES
from api.transactions.payments.initiation_provider import (
  PaymentCancelResult,
  PaymentInitiationProvider,
  PaymentPartyContext,
  PaymentProviderError,
  provider_write_outcome,
)
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_types import provider_product

_TOLERANCE = Decimal("0.005")

type ReleaseResult = Literal["approved", "cancelled", "moved", "create_in_progress", "error"]


@dataclass(frozen=True, slots=True)
class ReleaseActor:
  """Who is acting: a person in a request, or the status sync (no user)."""

  user_id: UUID | None
  log: Any


# ── the release_payment_order RPC ───────────────────────────────────────────────────────────────────────────────

_EVENT = text("""
  INSERT INTO payment_order_events
    (company_id, payment_order_id, batch_id, event_type, from_status, to_status, provider_status, actor_user_id, detail)
  VALUES (:c, :id, :batch, :type, :from_status, :to_status, :provider_status, :u, CAST(:detail AS jsonb))
""")


def _closed_reason(order: Mapping[str, Any], invoice: Mapping[str, Any] | None) -> str | None:
  """Rule 2: nothing left to pay means nothing left to sign. An order that pays no invoice (skattekonto, salary) has nothing that
  closes under it."""
  if order["purpose"] != "supplier_invoice":
    return None
  if invoice is None:
    return "invoice_missing"
  if invoice["is_credit_note"]:
    return "invoice_credit_note"
  if invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES:
    return f"invoice_{invoice['status']}"
  if invoice["remaining_amount"] is not None and order["amount"] > invoice["remaining_amount"] + _TOLERANCE:
    return "amount_exceeds_remaining"
  return None


async def release_payment_order(
  session: AsyncSession,
  company_id: UUID,
  order_id: UUID,
  batch_id: UUID | None,
  provider_payment_id: str | None,
  provider_status: str | None,
  reason: str,
  error_code: str | None = None,
  user_id: UUID | None = None,
) -> dict[str, Any]:
  """The `release_payment_order(p_company_id, p_order_id, p_batch_id, p_provider_payment_id, p_provider_status, p_reason, p_error_code,
  p_user_id)` RPC: `{ok, status}` (approved, or cancelled when the invoice no longer needs paying), or `{ok: False, code}` (moved,
  create_in_progress)."""
  async with session.begin_nested():
    return await _release(session, {"c": company_id, "id": order_id}, batch_id, provider_payment_id, provider_status, reason, error_code, user_id)


async def _release(
  session: AsyncSession,
  ids: dict[str, UUID],
  batch_id: UUID | None,
  provider_payment_id: str | None,
  provider_status: str | None,
  reason: str,
  error_code: str | None,
  user_id: UUID | None,
) -> dict[str, Any]:
  # The invoice before the order (the claim's lock order).
  invoice = (
    (
      await session.execute(
        text("""
          SELECT si.status, si.is_credit_note, si.remaining_amount FROM supplier_invoices si
           WHERE si.company_id = :c AND si.id = (SELECT po.supplier_invoice_id FROM payment_orders po WHERE po.id = :id AND po.company_id = :c)
             FOR UPDATE
        """),
        ids,
      )
    )
    .mappings()
    .one_or_none()
  )
  order = (
    (
      await session.execute(
        text("""
          SELECT purpose, batch_id, status, amount, provider_payment_id, outcome_unknown_at, create_started_at
            FROM payment_orders WHERE id = :id AND company_id = :c FOR UPDATE
        """),
        ids,
      )
    )
    .mappings()
    .one_or_none()
  )
  if (
    order is None
    or order["batch_id"] != batch_id
    or order["status"] not in ("submitted", "awaiting_signature")
    or order["provider_payment_id"] != provider_payment_id
    or order["outcome_unknown_at"] is not None
  ):
    return {"ok": False, "code": "moved"}
  if order["create_started_at"] is not None and error_code is None:
    return {"ok": False, "code": "create_in_progress"}

  async def record(type_: str, detail: Mapping[str, Any], *, batch: UUID | None = None, status: str | None = None, **moved: str) -> None:
    fields = {"batch": batch, "type": type_, "from_status": None, "to_status": None, "provider_status": status, "u": user_id, **moved}
    await session.execute(_EVENT, {**ids, **fields, "detail": json.dumps(detail)})

  if provider_payment_id is not None:
    detail = {"provider_payment_id": provider_payment_id, "reason": reason}
    await record("provider_cancelled", detail, batch=batch_id, status=provider_status)
  if order["status"] == "awaiting_signature":
    await session.execute(text("UPDATE payment_orders SET status = 'submitted' WHERE id = :id"), {"id": ids["id"]})
  await session.execute(
    text("""
      UPDATE payment_orders
         SET status = 'approved', batch_id = NULL, provider_payment_id = NULL, provider_payment_product = NULL,
             provider_status = coalesce(CAST(:status AS text), provider_status),
             provider_status_at = CASE WHEN CAST(:status AS text) IS NOT NULL THEN now() ELSE provider_status_at END,
             provider_error_code = coalesce(CAST(:error AS text), provider_error_code), create_started_at = NULL
       WHERE id = :id
    """),
    {"id": ids["id"], "status": provider_status, "error": error_code},
  )
  released = {"reason": reason, "code": error_code, "cancelled_payment_id": provider_payment_id}
  await record("released", {k: v for k, v in released.items() if v is not None}, batch=batch_id, from_status="submitted", to_status="approved")

  closed = _closed_reason(order, invoice)
  if closed is None:
    return {"ok": True, "status": "approved"}
  await session.execute(
    text("UPDATE payment_orders SET status = 'cancelled', cancelled_at = now(), cancelled_by = :u WHERE id = :id"), {"id": ids["id"], "u": user_id}
  )
  await record("cancelled", {"reason": closed}, from_status="approved", to_status="cancelled")
  return {"ok": True, "status": "cancelled"}


# ── release.ts ──────────────────────────────────────────────────────────────────────────────────────────────────


async def keep_written(session: AsyncSession) -> None:
  """Commit what must outlast this call: Accounted's writes were autocommitted, and a bank cancel cannot be rolled back with a request
  or job that fails later."""
  if not session.in_nested_transaction():
    await session.commit()


async def release_order(
  session: AsyncSession,
  actor: ReleaseActor,
  *,
  company_id: UUID,
  order_id: UUID,
  batch_id: UUID | None,
  provider_payment_id: str | None,
  provider_status: str | None,
  reason: str,
  error_code: str | None = None,
) -> ReleaseResult:
  """releasePaymentOrder: back to approved (or cancelled when the invoice no longer needs paying), recording a confirmed cancel in the
  same transaction. Tried twice; a release that cannot be written after a bank cancel goes to the error log with its ids, and the
  status sync later reads the payment cancelled at the bank."""
  for _ in range(2):
    try:
      result = await release_payment_order(session, company_id, order_id, batch_id, provider_payment_id, provider_status, reason, error_code, actor.user_id)
    except Exception:
      continue
    if result["ok"]:
      if provider_payment_id:
        await keep_written(session)
      return result["status"]
    return "create_in_progress" if result["code"] == "create_in_progress" else "moved"
  actor.log.error(
    "payment order could not be released",
    orderId=str(order_id),
    batchId=None if batch_id is None else str(batch_id),
    providerPaymentId=provider_payment_id,
    reason=reason,
  )
  return "error"


async def unpayable_orders(session: AsyncSession, orders: Sequence[Mapping[str, Any]]) -> set[UUID]:
  """unpayableOrders: orders whose invoice no longer needs paying: paid, credited, reversed, gone, or reduced below the order. Only an
  order that pays a supplier invoice can be one: a skattekonto or salary payment has no invoice that could close under it, so it stays
  payable here, in the signing and in the status sync alike."""
  invoice_orders = [o for o in orders if o["purpose"] == "supplier_invoice"]
  invoice_ids = sorted({o["supplier_invoice_id"] for o in invoice_orders if o["supplier_invoice_id"]})
  if not invoice_ids:
    return set()
  rows = await session.execute(
    text("SELECT id, company_id, status, is_credit_note, remaining_amount FROM supplier_invoices WHERE id = ANY(CAST(:ids AS uuid[]))"),
    {"ids": invoice_ids},
  )
  invoices = {row["id"]: row for row in rows.mappings()}

  def unpayable(order: Mapping[str, Any]) -> bool:
    invoice = invoices.get(order["supplier_invoice_id"])
    return (
      invoice is None
      or invoice["company_id"] != order["company_id"]
      or bool(invoice["is_credit_note"])
      or invoice["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES
      or order["amount"] > (invoice["remaining_amount"] or 0) + _TOLERANCE
    )

  return {o["id"] for o in invoice_orders if unpayable(o)}


async def _ask_bank_to_cancel(
  provider: PaymentInitiationProvider, party: PaymentPartyContext, order: Mapping[str, Any], log: Any
) -> tuple[PaymentCancelResult | None, Exception | None]:
  try:
    return await provider.cancel_payment(party, order["provider_payment_id"], provider_product(order)), None
  except Exception as e:
    log.warning("bank payment could not be cancelled", orderId=str(order["id"]), code=e.code if isinstance(e, PaymentProviderError) else "UNEXPECTED_ERROR")
    return None, e


async def cancel_and_release(
  session: AsyncSession,
  actor: ReleaseActor,
  company_id: UUID,
  provider: PaymentInitiationProvider,
  party: PaymentPartyContext,
  batch_id: UUID,
  order: Mapping[str, Any],
  reason: str,
) -> Literal["released", "cancelled", "kept", "moved"]:
  """cancelAndRelease: the bank holds a payment for this order in this signing: cancel it there, and only a confirmed cancel lets the
  order go. 'kept' leaves the order submitted with its payment id, for the status sync or a person; 'moved' means the order was no
  longer this payment in this signing, so nothing was asked of the bank."""
  payment_id = order["provider_payment_id"]
  if not payment_id:
    return "moved"
  scope = {"id": order["id"], "c": company_id, "batch": batch_id}
  try:
    async with session.begin_nested():
      now = (
        await session.execute(
          text("""
            SELECT status, outcome_unknown_at FROM payment_orders
             WHERE id = :id AND company_id = :c AND batch_id = :batch AND provider_payment_id = :payment
          """),
          {**scope, "payment": payment_id},
        )
      ).one_or_none()
  except DBAPIError:
    return "moved"
  if now is None or now.status not in ("submitted", "awaiting_signature") or now.outcome_unknown_at:
    return "moved"

  # A failed signing leaves its orders signable again, never mid-signing.
  if now.status == "awaiting_signature":
    await write_quietly(
      session,
      "UPDATE payment_orders SET status = 'submitted' WHERE id = :id AND company_id = :c AND batch_id = :batch AND status = 'awaiting_signature'",
      scope,
    )
  # No row lock is held while the bank answers: neither this order's nor one of an order let go before it.
  await keep_written(session)

  answer, _ = await _ask_bank_to_cancel(provider, party, order, actor.log)
  if answer is None or answer["outcome"] != "cancelled":
    detail = {
      "code": "BANK_CANCEL_NOT_CONFIRMED",
      "answer": answer["outcome"] if answer else "no_answer",
      "provider_payment_id": payment_id,
      "reason": reason,
    }
    await log_payment_order_events(
      session,
      [
        {
          "company_id": company_id,
          "payment_order_id": order["id"],
          "batch_id": batch_id,
          "event_type": "error",
          "provider_status": answer["providerStatus"] if answer else None,
          "actor_user_id": actor.user_id,
          "detail": detail,
        }
      ],
      actor.log,
    )
    await keep_written(session)
    return "kept"
  released = await release_order(
    session,
    actor,
    company_id=company_id,
    order_id=order["id"],
    batch_id=batch_id,
    provider_payment_id=payment_id,
    provider_status=answer["providerStatus"],
    reason=reason,
  )
  if released == "approved":
    return "released"
  if released == "cancelled":
    return "cancelled"
  actor.log.error(
    "bank cancelled a payment but its order was not released",
    orderId=str(order["id"]),
    batchId=str(batch_id),
    providerPaymentId=payment_id,
    result=released,
  )
  return "kept"


async def write_quietly(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> int:
  """A write whose failure the TS never looked at (supabase-js answered it as an unread `error`): the rows it changed, 0 on a failure."""
  try:
    async with session.begin_nested():
      return len((await session.execute(text(f"{sql} RETURNING id"), dict(params))).all())
  except DBAPIError:
    return 0


@dataclass(slots=True)
class StoppedSigning:
  """Where stopping a signing left its orders (stop_signing_orders)."""

  released: list[dict[str, Any]] = field(default_factory=list)
  """`{order, providerPaymentId}`: orders back to approved after the bank confirmed the cancel of their payment."""
  kept: list[UUID] = field(default_factory=list)
  """Orders whose cancel the bank did not confirm: still submitted with their payment id, for a person."""


async def stop_signing_orders(
  session: AsyncSession,
  actor: ReleaseActor,
  company_id: UUID,
  provider: PaymentInitiationProvider,
  party: PaymentPartyContext,
  batch_id: UUID,
  orders: Sequence[Mapping[str, Any]],
  reason: str,
  handled: Collection[UUID] = frozenset(),
) -> StoppedSigning:
  """stopSigningOrders: a signing that cannot go on, or whose BankID ended unsigned. Each of its orders ends where the bank leaves it: a
  payment that exists is cancelled there first (cancel_and_release); a claimed order that was never sent is released. An order with a
  create in flight, an unknown outcome, or one already handled by the caller is left alone. The signing batch ends as failed."""
  stopped = StoppedSigning()
  for order in orders:
    if order["id"] in handled or order["create_started_at"] or order["outcome_unknown_at"]:
      continue
    if order["provider_payment_id"] and order["status"] in ("submitted", "awaiting_signature"):
      result = await cancel_and_release(session, actor, company_id, provider, party, batch_id, order, reason)
      if result == "released":
        stopped.released.append({"order": order, "providerPaymentId": order["provider_payment_id"]})
      elif result == "kept":
        stopped.kept.append(order["id"])
    elif not order["provider_payment_id"] and order["status"] == "submitted":
      await release_order(
        session,
        actor,
        company_id=company_id,
        order_id=order["id"],
        batch_id=batch_id,
        provider_payment_id=None,
        provider_status=None,
        reason=reason,
      )
  await write_quietly(
    session,
    "UPDATE payment_order_batches SET status = 'failed' WHERE id = :id AND company_id = :c AND status IN ('created', 'awaiting_signature')",
    {"id": batch_id, "c": company_id},
  )
  return stopped


async def end_failed_signing(
  session: AsyncSession,
  actor: ReleaseActor,
  company_id: UUID,
  provider: PaymentInitiationProvider,
  party: PaymentPartyContext,
  signing: Mapping[str, Any],
  orders: Sequence[Mapping[str, Any]],
  failure: Mapping[str, Any],
) -> StoppedSigning | None:
  """endFailedSigning over `signing` ({batchId, authorisationId}) and `failure` ({reason, detail}): a signing whose BankID the bank
  reports failed: nobody signed, and the bank pays nothing unsigned, so its payments are cancelled at the bank and its orders let go,
  whichever of the signing poll and the status sync sees it first (crm#1470). Only while the signing still waits for that very attempt
  (a restart since has its own authorisation id), and only the caller that ends it cancels. The signing is failed before the first
  cancel: nothing offers a failed signing to be signed again, so no restart starts on payments being cancelled. None when the attempt
  was no longer current: nothing was done."""
  batch_id = signing["batchId"]
  ended = await write_quietly(
    session,
    """
      UPDATE payment_order_batches SET status = 'failed'
       WHERE id = :id AND company_id = :c AND status = 'awaiting_signature' AND provider_authorisation_id = :authorisation
    """,
    {"id": batch_id, "c": company_id, "authorisation": signing["authorisationId"]},
  )
  if ended != 1:
    return None
  event = {"company_id": company_id, "batch_id": batch_id, "event_type": "error", "actor_user_id": actor.user_id, "detail": failure["detail"]}
  await log_payment_order_events(session, [event], actor.log)
  await keep_written(session)
  return await stop_signing_orders(session, actor, company_id, provider, party, batch_id, orders, failure["reason"])


async def cancel_for_closed_invoice(
  session: AsyncSession, actor: ReleaseActor, provider: PaymentInitiationProvider, party: PaymentPartyContext, order: Mapping[str, Any]
) -> Literal["cancelled", "released", "held", "retry", "moved"]:
  """cancelForClosedInvoice: an order's payment waits unsigned at the bank and its invoice no longer needs paying: cancel the payment
  there. A confirmed cancel cancels the order (release_payment_order finds the invoice closed). A cancel that never reached the bank is
  tried again later ('retry'); any other answer holds the order for a person ('held'), recorded as a cancel_requested event that the
  status sync does not repeat."""
  payment_id = order["provider_payment_id"]
  if not payment_id or order["status"] != "submitted":
    return "moved"
  try:
    async with session.begin_nested():
      current = await session.scalar(
        text("SELECT id FROM payment_orders WHERE id = :id AND company_id = :c AND status = 'submitted' AND provider_payment_id = :payment"),
        {"id": order["id"], "c": order["company_id"], "payment": payment_id},
      )
  except DBAPIError:
    current = None
  if current is None:
    return "moved"
  answer, error = await _ask_bank_to_cancel(provider, party, order, actor.log)
  if answer is None and provider_write_outcome(error) == "not_sent":
    return "retry"
  if answer and answer["outcome"] == "cancelled":
    released = await release_order(
      session,
      actor,
      company_id=order["company_id"],
      order_id=order["id"],
      batch_id=order["batch_id"],
      provider_payment_id=payment_id,
      provider_status=answer["providerStatus"],
      reason="INVOICE_CLOSED",
    )
    if released == "cancelled":
      return "cancelled"
    if released == "approved":
      return "released"
    return "moved" if released == "moved" else "held"
  await log_payment_order_events(
    session,
    [
      {
        "company_id": order["company_id"],
        "payment_order_id": order["id"],
        "batch_id": order["batch_id"],
        "event_type": "cancel_requested",
        "from_status": order["status"],
        "provider_status": answer["providerStatus"] if answer else None,
        "actor_user_id": actor.user_id,
        "detail": {
          "source": "invoice_closed",
          "provider_payment_id": payment_id,
          "answer": answer["outcome"] if answer else "no_answer",
          "provider_code": error.code if isinstance(error, PaymentProviderError) else None,
        },
      }
    ],
    actor.log,
  )
  return "held"
