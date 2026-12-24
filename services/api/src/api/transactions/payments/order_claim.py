"""Claiming approved bank payment orders into one signing, and starting a signing again: the claim_payment_orders_for_signing and
rebatch_payment_orders_for_signing RPCs, called by order_signing.

Invoices are locked first, then the signing, then the orders: the order every writer that touches them takes them in (an invoice UPDATE
firing cancel_open_payment_orders_for_closed_invoice, create_payment_orders, release_payment_order, the settlement triggers), so two of
them wait for each other in turn instead of each holding what the other needs.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.rpc_common import RpcRaise
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES

_ORDERS = "po.company_id = :c AND po.id = ANY(CAST(:ids AS uuid[]))"


def payment_order_row(row: Mapping[str, Any]) -> dict[str, Any]:
  """A payment_orders row as the order modules read it: its execution date is an ISO day."""
  return {**row, "requested_execution_date": row["requested_execution_date"].isoformat()}


def _refused(code: str, details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, "details": details}


async def _check_writer(session: AsyncSession, company_id: UUID, user_id: UUID | None) -> None:
  if user_id is None:
    raise RpcRaise("unauthorized: no actor", "42501")
  role = await session.scalar(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
  if role not in ("owner", "admin", "member"):
    raise RpcRaise(f"unauthorized: caller has no write role in company {company_id}", "42501")


async def _lock_invoices(session: AsyncSession, orders: str, params: Mapping[str, Any]) -> None:
  await session.execute(
    text(f"""
      SELECT si.id FROM supplier_invoices si
       WHERE si.company_id = :c AND si.id IN (SELECT po.supplier_invoice_id FROM payment_orders po WHERE {orders})
       ORDER BY si.id FOR UPDATE
    """),
    dict(params),
  )


async def _lock_orders(session: AsyncSession, orders: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  rows = await session.execute(text(f"SELECT po.* FROM payment_orders po WHERE {orders} ORDER BY po.id FOR UPDATE"), dict(params))
  return [dict(row) for row in rows.mappings()]


async def _ineligible(session: AsyncSession, scope: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The orders whose invoice no longer owes their amount. An order that pays no invoice is never one."""
  rows = await session.execute(
    text(f"""
      SELECT po.id::text AS id, po.supplier_invoice_id::text AS supplier_invoice_id,
             CASE WHEN si.is_credit_note THEN 'credit_note'
                  WHEN si.status <> ALL(CAST(:payable AS text[])) THEN 'not_payable'
                  ELSE 'amount_exceeds_remaining' END AS reason
        FROM payment_orders po
        JOIN supplier_invoices si ON si.id = po.supplier_invoice_id AND si.company_id = po.company_id
       WHERE {_ORDERS}
         AND (si.is_credit_note OR si.status <> ALL(CAST(:payable AS text[])) OR po.amount > si.remaining_amount + 0.005)
       ORDER BY po.id
    """),
    {**scope, "payable": list(PAYABLE_SUPPLIER_INVOICE_STATUSES)},
  )
  return [dict(row) for row in rows.mappings()]


async def _insert_signing(session: AsyncSession, scope: Mapping[str, Any], user_id: UUID, provider: str) -> dict[str, Any]:
  """The signing batch of these orders: a basket for several, the payment itself for one."""
  row = await session.execute(
    text(f"""
      INSERT INTO payment_order_batches (company_id, user_id, provider, signing_target, status, order_count, total_amount, currency)
      SELECT :c, :u, :provider, CASE WHEN count(*) > 1 THEN 'basket' ELSE 'payment' END, 'created', count(*), round(sum(po.amount), 2), min(po.currency)
        FROM payment_orders po WHERE {_ORDERS}
      RETURNING *
    """),
    {**scope, "u": user_id, "provider": provider},
  )
  return dict(row.mappings().one())


async def _orders(session: AsyncSession, scope: Mapping[str, Any]) -> list[dict[str, Any]]:
  rows = await session.execute(text(f"SELECT po.* FROM payment_orders po WHERE {_ORDERS} ORDER BY po.id"), dict(scope))
  return [payment_order_row(row) for row in rows.mappings()]


async def claim_payment_orders_for_signing(
  session: AsyncSession, company_id: UUID, order_ids: Sequence[UUID | str], provider: str, user_id: UUID | None = None
) -> dict[str, Any]:
  """The `claim_payment_orders_for_signing(p_company_id, p_order_ids, p_provider, p_user_id)` RPC: `{ok, batch, orders}` with the
  approved orders moved to submitted under one signing, or `{ok: False, code, details}` (invalid_payload, not_found, not_approved,
  mixed_accounts, mixed_currency, ineligible) with nothing moved. Raises 42501 for a caller without a write role."""
  async with session.begin_nested():
    await _check_writer(session, company_id, user_id)
    assert user_id is not None
    return await _claim(session, company_id, sorted({UUID(str(id_)) for id_ in order_ids if id_ is not None}), provider, user_id)


async def _claim(session: AsyncSession, company_id: UUID, ids: list[UUID], provider: str, user_id: UUID) -> dict[str, Any]:
  if not ids or provider != "open_payments":
    return _refused("invalid_payload", "orders and a known provider are required")
  scope = {"c": company_id, "ids": ids}
  await _lock_invoices(session, _ORDERS, scope)
  orders = await _lock_orders(session, _ORDERS, scope)

  if missing := [str(id_) for id_ in ids if id_ not in {o["id"] for o in orders}]:
    return _refused("not_found", missing)
  if not_approved := [{"id": str(o["id"]), "status": o["status"]} for o in orders if o["status"] != "approved"]:
    return _refused("not_approved", not_approved)
  if len({o["cash_account_id"] for o in orders if o["cash_account_id"] is not None}) > 1:
    return _refused("mixed_accounts", "one signing pays from one account")
  if len({o["currency"] for o in orders}) > 1:
    return _refused("mixed_currency", "one signing pays in one currency")
  if ineligible := await _ineligible(session, scope):
    return _refused("ineligible", ineligible)

  batch = await _insert_signing(session, scope, user_id, provider)
  moved = {**scope, "u": user_id, "batch": batch["id"], "provider": provider}
  # An order claimed before (its payment cancelled at the bank, or never sent) gets a new end-to-end id: a bank may refuse a repeated
  # one. The event keeps the old id first, so a debit that still carries it settles.
  await session.execute(
    text(f"""
      INSERT INTO payment_order_events (company_id, payment_order_id, batch_id, event_type, from_status, to_status, actor_user_id, detail)
      SELECT :c, po.id, :batch, 'submitted', 'approved', 'submitted', :u,
             CASE WHEN po.submitted_at IS NOT NULL THEN jsonb_build_object('previous_end_to_end_id', po.end_to_end_id) ELSE '{{}}'::jsonb END
        FROM payment_orders po WHERE {_ORDERS}
    """),
    moved,
  )
  # A new attempt starts without the last one's answer.
  await session.execute(
    text(f"""
      UPDATE payment_orders po
         SET status = 'submitted', provider = :provider, batch_id = :batch, submitted_by = :u, submitted_at = now(),
             end_to_end_id = CASE WHEN po.submitted_at IS NOT NULL THEN 'ACC' || replace(gen_random_uuid()::text, '-', '') ELSE po.end_to_end_id END,
             provider_error_code = NULL, provider_error_message = NULL
       WHERE {_ORDERS}
    """),
    moved,
  )
  return {"ok": True, "batch": batch, "orders": await _orders(session, scope)}


async def rebatch_payment_orders_for_signing(session: AsyncSession, company_id: UUID, batch_id: UUID, user_id: UUID | None = None) -> dict[str, Any]:
  """The `rebatch_payment_orders_for_signing(p_company_id, p_batch_id, p_user_id)` RPC: `{ok, same, batch, orders}` (the same signing
  again, or the payments still waiting moved to a new one), or `{ok: False, code, details}` (not_found, not_active, create_in_progress,
  nothing_to_sign, ineligible). Raises 42501 for a caller without a write role."""
  async with session.begin_nested():
    await _check_writer(session, company_id, user_id)
    assert user_id is not None
    return await _rebatch(session, company_id, batch_id, user_id)


async def _rebatch(session: AsyncSession, company_id: UUID, batch_id: UUID, user_id: UUID) -> dict[str, Any]:
  in_signing, signing = "po.company_id = :c AND po.batch_id = :batch", {"c": company_id, "batch": batch_id}
  await _lock_invoices(session, in_signing, signing)
  found = await session.execute(text("SELECT * FROM payment_order_batches WHERE id = :batch AND company_id = :c FOR UPDATE"), signing)
  old = found.mappings().one_or_none()
  if old is None:
    return _refused("not_found", str(batch_id))
  if old["status"] not in ("created", "failed"):
    return _refused("not_active", old["status"])
  orders = await _lock_orders(session, in_signing, signing)

  # A claimed order with neither a payment id nor an unknown outcome: its create is in flight, or never started. Signing now could
  # leave it behind in a signing that moves on without it.
  submitted = [o for o in orders if o["status"] == "submitted" and o["outcome_unknown_at"] is None]
  if unfinished := [str(o["id"]) for o in submitted if o["provider_payment_id"] is None]:
    return _refused("create_in_progress", unfinished)
  ids = [o["id"] for o in submitted]
  if not ids:
    return _refused("nothing_to_sign", str(batch_id))
  scope = {"c": company_id, "ids": ids}
  if ineligible := await _ineligible(session, scope):
    return _refused("ineligible", ineligible)

  # Nothing dropped out and the bank has the signing target: the same signing.
  complete = len(ids) == len(orders) == old["order_count"]
  if old["status"] == "created" and complete and (old["signing_target"] == "payment" or old["provider_batch_id"] is not None):
    return {"ok": True, "same": True, "batch": dict(old), "orders": await _orders(session, scope)}

  batch = await _insert_signing(session, scope, user_id, old["provider"])
  await session.execute(text(f"UPDATE payment_orders po SET batch_id = :batch WHERE {_ORDERS}"), {**scope, "batch": batch["id"]})
  if old["status"] == "created":
    await session.execute(text("UPDATE payment_order_batches SET status = 'cancelled' WHERE id = :id"), {"id": old["id"]})
  await session.execute(
    text(f"""
      INSERT INTO payment_order_events (company_id, payment_order_id, batch_id, event_type, actor_user_id, detail)
      SELECT :c, po.id, :batch, 'rebatched', :u, jsonb_build_object('from_batch_id', CAST(:old AS text))
        FROM payment_orders po WHERE {_ORDERS}
    """),
    {**scope, "batch": batch["id"], "u": user_id, "old": str(old["id"])},
  )
  return {"ok": True, "same": False, "batch": batch, "orders": await _orders(session, scope)}
