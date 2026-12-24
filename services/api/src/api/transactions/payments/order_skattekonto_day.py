"""One open skattekonto payment per company and execution day (uq_payment_orders_open_skattekonto_per_date, crm#1485; port of
src/lib/payments/orders/skattekonto-day.ts, ported early by banking.api.15 for the approval and the preparation; the signing view's
part is banking.api.16's).

Preparing a payment adds to the day's open order (create_skattekonto_payment_order); this is the other half: a draft whose day has
passed moves to the next banking day when it is approved or signed, and that day may already hold an open order. The move is refused
before anything is written, with SKATTEKONTO_PAYMENT_DAY_TAKEN (409), never left to the index as a 500.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code
from api.invoices.service import OperationOutcome
from api.transactions.payments.bank_days import execution_date_for, previous_bank_day_iso
from api.transactions.payments.order_status import PaymentOrderStatus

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
