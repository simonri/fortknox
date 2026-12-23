"""Appending to a bank payment order's log, payment_order_events (recordPaymentOrderEvents and logPaymentOrderEvents of
src/lib/payments/orders/types.ts, ported early by banking.delta.18; the rest of that file is banking.api.17's)."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_INSERT = text("""
  INSERT INTO payment_order_events
    (company_id, payment_order_id, batch_id, event_type, from_status, to_status, provider_status, actor_user_id, detail)
  VALUES (CAST(:company_id AS uuid), CAST(:payment_order_id AS uuid), CAST(:batch_id AS uuid), :event_type, :from_status, :to_status,
          :provider_status, CAST(:actor_user_id AS uuid), CAST(:detail AS jsonb))
""")
_IDS = ("company_id", "payment_order_id", "batch_id", "actor_user_id")
_TEXTS = ("event_type", "from_status", "to_status", "provider_status")


async def record_payment_order_events(session: AsyncSession, events: Sequence[Mapping[str, Any]]) -> bool:
  """Append events and report whether they were written; never raises. The one insert site for payment_order_events. A caller whose
  next write depends on the event checks the answer: the database lets a payment id go only after a provider_cancelled event
  names it."""
  if not events:
    return True
  try:
    rows = [
      {
        **{k: str(e[k]) if e.get(k) is not None else None for k in _IDS},
        **{k: e.get(k) for k in _TEXTS},
        "detail": json.dumps(e.get("detail") or {}),
      }
      for e in events
    ]
    async with session.begin_nested():
      await session.execute(_INSERT, rows)
    return True
  except Exception:
    return False


async def log_payment_order_events(session: AsyncSession, events: Sequence[Mapping[str, Any]], log: Any) -> bool:
  """Append events that record what already happened, often at the bank: tried twice, and when both fail they go to the error log
  with their ids. Never raises: a failed write here must not undo a status the bank already reported."""
  if await record_payment_order_events(session, events) or await record_payment_order_events(session, events):
    return True
  log.error(
    "payment order events could not be recorded",
    events=[
      {
        "companyId": e["company_id"],
        "orderId": e.get("payment_order_id"),
        "batchId": e.get("batch_id"),
        "type": e["event_type"],
        "detail": e.get("detail") or {},
      }
      for e in events
    ],
  )
  return False
