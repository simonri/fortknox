"""One open skattekonto payment per company and execution day (uq_payment_orders_open_skattekonto_per_date, crm#1485; port of
src/lib/payments/orders/skattekonto-day.ts).

Preparing a payment adds to the day's open order (create_skattekonto_payment_order); this is the other half: a draft whose day has
passed moves to the next banking day when it is approved or signed, and that day may already hold an open order. The move is refused
before anything is written, with SKATTEKONTO_PAYMENT_DAY_TAKEN (409), never left to the index as a 500.
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code
from api.invoices.service import OperationOutcome
from api.money import Number, round_ore
from api.transactions.payments.bank_days import execution_date_for, previous_bank_day_iso
from api.transactions.payments.order_skattekonto_underway import is_skattekonto_payment_underway
from api.transactions.payments.order_status import SIGNED_PAYMENT_ORDER_STATUSES, PaymentOrderStatus

OPEN_SKATTEKONTO_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = (
  "draft",
  "approved",
  "submitted",
  "awaiting_signature",
  "awaiting_second_signer",
  "accepted",
)
"""An open skattekonto order: from the draft until the bank accepted it. The database allows one per company and execution day."""

SKATTEKONTO_DAY_TAKEN = "SKATTEKONTO_PAYMENT_DAY_TAKEN"


def skattekonto_payment_day_for(due_date: str, today: str) -> str:
  """skattekontoPaymentDayFor: the day a payment towards a due date goes out unless the person picks another: the banking day before
  Skatteverket draws, so the money is on the skattekonto by the due date, and never before the earliest day the bank takes."""
  return execution_date_for(previous_bank_day_iso(due_date), today)


async def read_open_skattekonto_order_on_day(session: AsyncSession, company_id: UUID | str, day: str) -> dict[str, Any] | None:
  """readOpenSkattekontoOrderOnDay: the open skattekonto order on a day ({id, status, amount, batch_id}; the index allows one), or None."""
  row = (
    (
      await session.execute(
        text("""
          SELECT id, status, amount, batch_id FROM payment_orders
           WHERE company_id = :c AND purpose = 'skattekonto' AND requested_execution_date = CAST(CAST(:day AS text) AS date)
             AND status = ANY(CAST(:statuses AS text[]))
        """),
        {"c": company_id, "day": day, "statuses": list(OPEN_SKATTEKONTO_ORDER_STATUSES)},
      )
    )
    .mappings()
    .first()
  )
  return dict(row) if row else None


def is_skattekonto_day_in_payment(order: Mapping[str, Any]) -> bool:
  """isSkattekontoDayInPayment: whether a day's open order is in payment: claimed for signing, signed, or at the bank. A new payment on
  that day is then refused (SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT). An order nobody signed yet (a draft, or approved and not claimed for
  signing) takes a new payment as an addition instead. In payment is not paying: only a signed or executed order pays a declaration."""
  return order["status"] not in ("draft", "approved") or bool(order["batch_id"])


def is_skattekonto_payment_signed(order: Mapping[str, Any], now: datetime) -> bool:
  """isSkattekontoPaymentSigned over an order's `status` and `signing`: whether a bank payment to the skattekonto will pay: executed, or
  signed, so the bank pays it on its date unless it is cancelled there (SIGNED_PAYMENT_ORDER_STATUSES). One waiting for its BankID counts
  only while that signing can still finish, or once it finished, as Hem reads it (is_skattekonto_payment_underway): a BankID nobody
  finished, which the status sync cannot read, never pays. One that reached the bank unsigned (submitted) never executes, and one claimed
  for signing is not signed yet: both are in payment for the day (is_skattekonto_day_in_payment), and neither pays."""
  if order["status"] == "executed":
    return True
  return order["status"] in SIGNED_PAYMENT_ORDER_STATUSES and is_skattekonto_payment_underway(order, now)


async def read_skattekonto_payments_towards(session: AsyncSession, company_id: UUID | str, due_date: str) -> list[dict[str, Any]]:
  """readSkattekontoPaymentsTowards: the bank payments to the skattekonto made towards a due date ({id, status, amount, batch_id,
  requested_execution_date, signing}): in payment (claimed for signing, signed or at the bank) or executed, on a day from the one it goes
  out on by default (the banking day before the draw) through the due date itself, where a payment signed on that banking day after the
  bank's cut-off goes out. The days do not move with today, and the next due date's payment goes out on its own banking day before, a
  month later. A payment made after the due date, or on a day picked earlier, is not read: the orders do not record which declaration
  they pay, and such a day may be another period's. A draft, or an approved order nobody claimed for signing, is left out: a new payment
  joins it. Of the rest, only a signed or executed one pays (is_skattekonto_payment_signed). Earliest day first."""
  rows = await session.execute(
    text("""
      SELECT o.id, o.status, o.amount, o.batch_id, o.requested_execution_date::text AS requested_execution_date,
             b.id AS signing, b.status AS signing_status, b.signing_started_at
        FROM payment_orders o LEFT JOIN payment_order_batches b ON b.id = o.batch_id
       WHERE o.company_id = :c AND o.purpose = 'skattekonto' AND o.requested_execution_date BETWEEN :first AND :due
         AND o.status = ANY(CAST(:statuses AS text[]))
       ORDER BY o.requested_execution_date
    """),
    {
      "c": company_id,
      "first": date.fromisoformat(previous_bank_day_iso(due_date)),
      "due": date.fromisoformat(due_date),
      "statuses": [*OPEN_SKATTEKONTO_ORDER_STATUSES, "executed"],
    },
  )
  orders = []
  for row in rows.mappings():
    order = {key: row[key] for key in ("id", "status", "amount", "batch_id", "requested_execution_date")}
    order["signing"] = {"status": row["signing_status"], "signing_started_at": row["signing_started_at"]} if row["signing"] else None
    if order["status"] == "executed" or is_skattekonto_day_in_payment(order):
      orders.append(order)
  return orders


def skattekonto_payment_pays_declaration(payment: Mapping[str, Any], declared: Number, now: datetime) -> bool:
  """skattekontoPaymentPaysDeclaration: whether a bank payment to the skattekonto pays a declaration: it is signed or executed
  (is_skattekonto_payment_signed), and its amount is the declaration's, to the öre, as the dialog's possible_duplicate reads a payment of
  the same amount (order_prepare_skattekonto). The orders do not record which declaration they pay, and a larger one on the same day may
  be another declaration's (the momsdeklaration is often due the same 12th as the AGI), so a larger amount is never read as paying this
  one."""
  owed = round_ore(declared)
  return is_skattekonto_payment_signed(payment, now) and owed > 0 and round_ore(payment["amount"]) == owed


def is_day_taken_error(error: DBAPIError) -> bool:
  """isDayTakenError: the unique index answered, so another open skattekonto order got the day first."""
  return pg_error_code(error) == "23505"


def day_taken_refusal(order_id: UUID | str, day: str, holder: Mapping[str, Any] | None) -> OperationOutcome:
  details = {"payment_order_id": str(order_id), "requested_execution_date": day}
  if holder:
    details |= {"existing_payment_order_id": str(holder["id"]), "existing_status": holder["status"]}
  return OperationOutcome(ok=False, code=SKATTEKONTO_DAY_TAKEN, details=details)


async def skattekonto_day_refusal(session: AsyncSession, company_id: UUID | str, moves: Sequence[tuple[Mapping[str, Any], str]]) -> OperationOutcome | None:
  """skattekontoDayRefusal: the first skattekonto order in `moves` (an order's id and purpose, and its new day) whose day is held by
  another open skattekonto order (or by an earlier order of the same selection), as a refusal; None when every move is free. Orders of
  other purposes are not read: the index covers the skattekonto alone."""
  skattekonto = [(order, to) for order, to in moves if order["purpose"] == "skattekonto"]
  if not skattekonto:
    return None
  held = (
    (
      await session.execute(
        text("""
          SELECT id, status, requested_execution_date::text AS day FROM payment_orders
           WHERE company_id = :c AND purpose = 'skattekonto' AND requested_execution_date = ANY(CAST(CAST(:days AS text[]) AS date[]))
             AND status = ANY(CAST(:statuses AS text[]))
        """),
        {"c": company_id, "days": sorted({to for _, to in skattekonto}), "statuses": list(OPEN_SKATTEKONTO_ORDER_STATUSES)},
      )
    )
    .mappings()
    .all()
  )
  moving = {order["id"] for order, _ in skattekonto}
  claimed: dict[str, Any] = {}
  for order, to in skattekonto:
    holder = next((h for h in held if h["day"] == to and h["id"] not in moving), None)
    if holder is not None:
      return day_taken_refusal(order["id"], to, dict(holder))
    if to in claimed:
      return day_taken_refusal(order["id"], to, {"id": claimed[to], "status": "draft"})
    claimed[to] = order["id"]
  return None
