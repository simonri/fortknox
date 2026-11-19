"""The create_supplier_payment_batch RPC (db_objects: purchasing, python_service), ported by purchasing.api.01 for
the payment-batches routes (its stub served banking.api.06's lib/payments/batch-service.ts).

It locks the selected invoices in id order, re-checks payability, the remaining amount and the active batches under
the lock, and writes the header and its items in one transaction (a savepoint here: the call applies whole or not at
all). Domain refusals answer `{ok: false, code, details}`; the tenant guard (42501) and constraint violations raise.
"""

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.rpc_common import RpcRaise, guard_jwt_member, session_user_id

_PAYABLE = ("registered", "approved", "partially_paid", "overdue")

_ITEM_COLUMNS = (
  "supplier_invoice_id",
  "amount",
  "payment_date",
  "payee_type",
  "payee_bankgiro",
  "payee_plusgiro",
  "payee_clearing",
  "payee_account",
  "payee_name",
  "payee_city",
  "reference_type",
  "reference",
)


def _jsonable(value: Any) -> Any:
  if isinstance(value, Decimal):
    return str(value)
  if isinstance(value, UUID):
    return str(value)
  if hasattr(value, "isoformat"):
    return value.isoformat()
  return value


def _items_json(items: Sequence[Mapping[str, Any]]) -> str:
  """p_items as the jsonb the RPC received (numbers keep their digits: amount travels as its decimal string)."""
  return json.dumps([{k: _jsonable(v) for k, v in item.items()} for item in items])


async def create_supplier_payment_batch(
  session: AsyncSession,
  company_id: UUID | str,
  batch_id: str,
  format_: str,
  msg_id: str,
  debtor_snapshot: dict[str, Any],
  items: list[dict[str, Any]],
  confirm_already_batched: bool = False,
  user_id: UUID | str | None = None,
) -> dict[str, Any] | None:
  async with session.begin_nested():
    return await _create(session, company_id, batch_id, format_, msg_id, debtor_snapshot, items, confirm_already_batched, user_id)


async def _create(
  session: AsyncSession,
  company_id: UUID | str,
  batch_id: str | None,
  format_: str,
  msg_id: str | None,
  debtor_snapshot: dict[str, Any] | None,
  items: Any,
  confirm_already_batched: bool,
  user_id: UUID | str | None,
) -> dict[str, Any]:
  # 1. Actor + tenant guard. A signed-in caller can never act as someone else: p_user_id is only for service paths.
  actor: Any = user_id
  if session_user_id(session) is not None:
    await guard_jwt_member(session, company_id)
    actor = session_user_id(session)
  if actor is None:
    raise RpcRaise("unauthorized: no actor", "42501")
  role = (
    await session.execute(
      text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {"c": str(company_id), "u": str(actor)}
    )
  ).scalar_one_or_none()
  if role is None or role not in ("owner", "admin", "member"):
    raise RpcRaise(f"unauthorized: caller has no write role in company {company_id}", "42501")

  # 2. Payload shape.
  if batch_id is None or msg_id is None or debtor_snapshot is None:
    return {"ok": False, "code": "create_failed", "details": "missing header fields"}
  if not isinstance(items, list) or len(items) == 0:
    return {"ok": False, "code": "create_failed", "details": "no items"}
  if format_ not in ("pain001", "bg_lb"):
    return {"ok": False, "code": "create_failed", "details": "unsupported format"}

  params = {"c": str(company_id), "items": _items_json(items)}

  # 3. Lock the invoices in id order: overlapping creates queue on the first shared row instead of deadlocking.
  await session.execute(
    text(
      """
      SELECT si.id FROM supplier_invoices si
       WHERE si.company_id = CAST(:c AS uuid)
         AND si.id IN (SELECT (x ->> 'supplier_invoice_id')::uuid FROM jsonb_array_elements(CAST(:items AS jsonb)) x)
       ORDER BY si.id FOR UPDATE
      """
    ),
    params,
  )

  # 4. Defense-in-depth rechecks under the lock (the payable list is PAYABLE_SUPPLIER_INVOICE_STATUSES).
  missing = (
    await session.execute(
      text(
        """
        SELECT jsonb_agg(jsonb_build_object('id', x.id, 'reason', 'not_found'))
          FROM (SELECT (e ->> 'supplier_invoice_id')::uuid AS id FROM jsonb_array_elements(CAST(:items AS jsonb)) e) x
         WHERE NOT EXISTS (SELECT 1 FROM supplier_invoices si WHERE si.id = x.id AND si.company_id = CAST(:c AS uuid))
        """
      ),
      params,
    )
  ).scalar_one_or_none()
  if missing is not None:
    return {"ok": False, "code": "ineligible", "details": missing}

  not_payable = (
    await session.execute(
      text(
        """
        SELECT jsonb_agg(jsonb_build_object('id', si.id, 'reason', CASE WHEN si.is_credit_note THEN 'credit_note' ELSE 'not_payable' END))
          FROM supplier_invoices si
         WHERE si.company_id = CAST(:c AS uuid)
           AND si.id IN (SELECT (x ->> 'supplier_invoice_id')::uuid FROM jsonb_array_elements(CAST(:items AS jsonb)) x)
           AND (si.status NOT IN ('registered', 'approved', 'partially_paid', 'overdue') OR si.is_credit_note)
        """
      ),
      params,
    )
  ).scalar_one_or_none()
  if not_payable is not None:
    return {"ok": False, "code": "ineligible", "details": not_payable}

  excessive = (
    await session.execute(
      text(
        """
        SELECT jsonb_agg(jsonb_build_object('id', si.id))
          FROM jsonb_array_elements(CAST(:items AS jsonb)) AS x
          JOIN supplier_invoices si ON si.id = (x ->> 'supplier_invoice_id')::uuid AND si.company_id = CAST(:c AS uuid)
         WHERE (x ->> 'amount')::numeric > si.remaining_amount + 0.005
        """
      ),
      params,
    )
  ).scalar_one_or_none()
  if excessive is not None:
    return {"ok": False, "code": "amount_exceeds_remaining", "details": excessive}

  # 5. Active batches, inside the transaction and after the lock (#1503).
  if not confirm_already_batched:
    already = (
      await session.execute(
        text(
          """
          SELECT jsonb_agg(jsonb_build_object('id', i.supplier_invoice_id, 'batch_id', b.id))
            FROM supplier_payment_batch_items i
            JOIN supplier_payment_batches b ON b.id = i.batch_id AND b.company_id = i.company_id
           WHERE i.company_id = CAST(:c AS uuid) AND b.status = 'created'
             AND i.supplier_invoice_id IN (SELECT (x ->> 'supplier_invoice_id')::uuid FROM jsonb_array_elements(CAST(:items AS jsonb)) x)
          """
        ),
        params,
      )
    ).scalar_one_or_none()
    if already is not None:
      return {"ok": False, "code": "already_batched", "details": already}

  # 6. Header + items; totals come from the items so header and rows can never disagree. The table CHECKs and the
  # composite company FKs still fire and abort the whole call.
  batch = (
    await session.execute(
      text(
        """
        INSERT INTO supplier_payment_batches (id, company_id, user_id, format, status, currency, total_amount, item_count, msg_id, debtor_snapshot)
        SELECT CAST(:id AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), :format, 'created', 'SEK', round(sum((x ->> 'amount')::numeric), 2), count(*),
               :msg_id, CAST(:debtor AS jsonb)
          FROM jsonb_array_elements(CAST(:items AS jsonb)) AS x
        RETURNING to_jsonb(supplier_payment_batches.*)
        """
      ),
      {**params, "id": str(batch_id), "u": str(actor), "format": format_, "msg_id": msg_id, "debtor": json.dumps(debtor_snapshot)},
    )
  ).scalar_one()

  columns = ", ".join(_ITEM_COLUMNS)
  await session.execute(
    text(
      f"""
      INSERT INTO supplier_payment_batch_items (batch_id, company_id, {columns})
      SELECT CAST(:id AS uuid), CAST(:c AS uuid), {", ".join("r." + c for c in _ITEM_COLUMNS)}
        FROM jsonb_to_recordset(CAST(:items AS jsonb)) AS r(
          supplier_invoice_id uuid, amount numeric, payment_date date, payee_type text, payee_bankgiro text, payee_plusgiro text,
          payee_clearing text, payee_account text, payee_name text, payee_city text, reference_type text, reference text)
      """
    ),
    {**params, "id": str(batch_id)},
  )

  return {"ok": True, "batch": batch}
