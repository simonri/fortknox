"""Apply what the bank reports about one payment to its order, forward only (port of src/lib/payments/orders/apply-state.ts).

A provider may report an earlier status than the one the order already has (a pending code after acceptance, a basket status that
lags its payments). Such a report updates provider_status for the record but never moves the order backwards: the move must be one
the lifecycle allows (can_move_payment_order, the same list the database trigger enforces).
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.payments.initiation_provider import ProviderPaymentState
from api.transactions.payments.order_events import log_payment_order_events
from api.transactions.payments.order_status import PaymentOrderStatus, can_move_payment_order


async def apply_provider_state(
  session: AsyncSession, order: Mapping[str, Any], state: ProviderPaymentState, actor_user_id: UUID | str | None, log: Any
) -> PaymentOrderStatus:
  """`order` holds at least id, company_id and status. The status the order has afterwards. A failed write raises and leaves the
  session usable."""
  now = datetime.now(UTC)
  current: PaymentOrderStatus = order["status"]
  reported = state["status"]
  # 'submitted' from the bank only means "received, nothing happened yet". It is never applied as a move: after a finalised signing
  # the bank can still answer RCVD for a moment, and awaiting_signature -> submitted is reserved for our own "signing abandoned,
  # sign again" path.
  moves = reported != current and reported != "submitted" and can_move_payment_order(current, reported)
  changes: dict[str, Any] = {"provider_status": state["providerStatus"] or None, "provider_status_at": now}
  if moves:
    changes["status"] = reported
    if reported in ("accepted", "awaiting_second_signer"):
      changes["signed_at"] = now
    if reported == "executed":
      changes["executed_at"] = now
    # The bank's reason for a refusal is kept on the order, as a refused create's is: Betalningar, Att göra and the mail read it
    # there.
    if (refusal := state.get("refusalCode")) is not None:
      changes["provider_error_code"] = refusal
  assignments = ", ".join(f"{column} = :{column}" for column in changes)
  async with session.begin_nested():
    # Compare-and-set on the status we read: a concurrent writer wins, we re-read next time.
    updated = (
      await session.execute(
        text(f"UPDATE payment_orders SET {assignments} WHERE id = :order_id AND company_id = :company_id AND status = :read_status RETURNING id"),
        {**changes, "order_id": order["id"], "company_id": order["company_id"], "read_status": current},
      )
    ).all()
  if not moves or len(updated) != 1:
    return current
  detail: dict[str, Any] = {}
  if state["messages"]:
    detail["messages"] = state["messages"]
  # Where the bank takes the second signature, recorded with the move that asks for one (order_second_signature).
  if state.get("secondSignatureViaApi"):
    detail["second_signature_via_api"] = True
  await log_payment_order_events(
    session,
    [
      {
        "company_id": order["company_id"],
        "payment_order_id": order["id"],
        "event_type": "status_changed",
        "from_status": current,
        "to_status": reported,
        "provider_status": state["providerStatus"],
        "actor_user_id": actor_user_id,
        "detail": detail,
      }
    ],
    log,
  )
  return reported
