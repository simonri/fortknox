"""Bank payment orders in the state a route test needs: skattekonto orders (they need no invoice), walked there the way the
bank flow moves them, and the signing they are in."""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DEBTOR = {"iban": "SE3550000000054910000003", "bic": "ESSESESS", "currency": "SEK", "name": "Företagskonto", "bank_name": "SEB"}

_PATH = ("approved", "submitted", "awaiting_signature", "awaiting_second_signer", "accepted")


async def insert_signing(session: AsyncSession, company: UUID, user_id: UUID, status: str = "awaiting_signature") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO payment_order_batches (company_id, user_id, provider, signing_target, status, order_count, total_amount, currency)
        VALUES (:c, :u, 'open_payments', 'basket', :s, 2, 1475, 'SEK') RETURNING id
      """),
      {"c": company, "u": user_id, "s": status},
    )
  ).scalar_one()


async def insert_order(
  session: AsyncSession,
  company: UUID,
  user_id: UUID,
  cash_account_id: UUID,
  *,
  day: int,
  status: str = "draft",
  signing: UUID | None = None,
  provider_payment_id: str | None = "pay",
  outcome_unknown: bool = False,
  second_signature_via_api: bool | None = None,
) -> str:
  """An order of 737.50 kr due on `day` October 2026 (one skattekonto order may be open per day)."""
  order_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO payment_orders (
        id, company_id, user_id, purpose, status, amount, currency, requested_execution_date, cash_account_id, debtor_snapshot,
        payee_type, payee_bankgiro, payee_name, payee_source, reference_type, reference, idempotency_key, created_at)
      VALUES (:id, :c, :u, 'skattekonto', 'draft', 737.5, 'SEK', :day, :cash, CAST(:debtor AS jsonb),
              'bankgiro', '50501055', 'Skatteverket', 'skatteverket', 'ocr', '1655446688087', :key, now() + make_interval(secs => :n))
    """),
    {
      "id": order_id,
      "c": company,
      "u": user_id,
      "day": date(2026, 10, day),
      "cash": cash_account_id,
      "debtor": json.dumps(DEBTOR),
      "key": str(uuid4()),
      "n": day,
    },
  )
  if status == "cancelled":
    await _move(session, order_id, {"status": "cancelled"})
  for step in _PATH[: _PATH.index(status) + 1] if status in _PATH else ():
    changes: dict[str, Any] = {"status": step}
    if step == "submitted":
      changes |= {"provider": "open_payments", "batch_id": signing, "provider_payment_id": f"{provider_payment_id}-{day}" if provider_payment_id else None}
    await _move(session, order_id, changes)
    if step == "awaiting_second_signer" and second_signature_via_api is not None:
      await session.execute(
        text("""
          INSERT INTO payment_order_events (company_id, payment_order_id, event_type, from_status, to_status, detail)
          VALUES (:c, :id, 'status_changed', 'awaiting_signature', 'awaiting_second_signer', CAST(:d AS jsonb))
        """),
        {"c": company, "id": order_id, "d": json.dumps({"second_signature_via_api": True} if second_signature_via_api else {})},
      )
  if outcome_unknown:
    await session.execute(text("UPDATE payment_orders SET outcome_unknown_at = now(), provider_payment_id = NULL WHERE id = :id"), {"id": order_id})
  return str(order_id)


async def _move(session: AsyncSession, order_id: UUID, changes: dict[str, Any]) -> None:
  sets = ", ".join(f"{column} = :{column}" for column in changes)
  await session.execute(text(f"UPDATE payment_orders SET {sets} WHERE id = :order_id"), {**changes, "order_id": order_id})
