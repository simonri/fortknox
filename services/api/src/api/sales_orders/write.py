"""src/lib/sales-orders/write.ts (ported early by invoicing.api.01): create and update a kundorder with its lines.

Numbers are allocated at creation (orders are not verifikationer; gaps are irrelevant). A failed line insert rolls the
header back so no empty order survives. The customer facts the lines were VAT-validated under are stored on the order.
"""

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.money import from_double, to_double
from api.sales_orders.lines import normalize_sales_order_lines
from api.sales_orders.load import fetch_invoiced_quantities, load_sales_order
from api.sales_orders.numbering import ensure_sales_order_number
from api.sales_orders.progress import qty_greater
from api.sales_orders.result import ServiceResult, code_from_pg_error, fail, fail_db

_EDITABLE_STATUSES = frozenset({"draft", "confirmed"})
_OMIT = object()


def _numeric(value: Any) -> Any:
  """A JS number bound to a numeric column: its shortest digits."""
  if value is None:
    return None
  if isinstance(value, float):
    return from_double(value)
  return value


async def _load_customer(session: AsyncSession, company_id: Any, customer_id: Any) -> tuple[dict[str, Any] | None, ServiceResult | None]:
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": str(customer_id), "c": str(company_id)}
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    row = None
  if row is None:
    return None, fail("CUSTOMER_NOT_FOUND", {"customerId": customer_id})
  return pg_row(row), None


def _insert_row(row: Mapping[str, Any], company_id: Any, order_id: Any) -> dict[str, Any]:
  return {
    "company_id": str(company_id),
    "sales_order_id": str(order_id),
    "sort_order": row["sort_order"],
    "line_type": row["line_type"],
    "description": row["description"],
    "quantity": _numeric(row["quantity"]),
    "unit": row["unit"],
    "unit_price": _numeric(row["unit_price"]),
    "discount_percent": _numeric(row["discount_percent"]),
    "vat_rate": _numeric(row["vat_rate"]),
    "line_total": _numeric(row["line_total"]),
    "article_id": row["article_id"],
    "revenue_account": row["revenue_account"],
    "dimensions": json.dumps(row["dimensions"] or {}),
  }


_ITEM_INSERT = text("""
  INSERT INTO sales_order_items (company_id, sales_order_id, sort_order, line_type, description, quantity, unit, unit_price, discount_percent,
                                 vat_rate, line_total, article_id, revenue_account, dimensions)
  VALUES (CAST(:company_id AS uuid), CAST(:sales_order_id AS uuid), :sort_order, :line_type, :description, :quantity, :unit, :unit_price,
          :discount_percent, :vat_rate, :line_total, CAST(:article_id AS uuid), :revenue_account, CAST(:dimensions AS jsonb))
""")


async def create_sales_order(
  session: AsyncSession, *, company_id: Any, user_id: Any, input_: Mapping[str, Any], source_invoice_id: str | None = None
) -> ServiceResult:
  """Create a draft order with its lines."""
  customer, failure = await _load_customer(session, company_id, input_["customer_id"])
  if failure is not None:
    return failure
  assert customer is not None

  lines = normalize_sales_order_lines(input_["items"], customer)
  if not lines.ok:
    return fail(lines.code or "INVOICE_CREATE_VAT_RULE_VIOLATION", lines.details)

  try:
    async with session.begin_nested():
      header_id = (
        await session.execute(
          text("""
            INSERT INTO sales_orders (company_id, user_id, customer_id, customer_type_snapshot, customer_vat_validated_snapshot, status,
                                      source_invoice_id, order_date, requested_delivery_date, currency, your_reference, our_reference,
                                      invoice_marking, notes,
                                      default_dimensions, subtotal, vat_amount, total)
            VALUES (CAST(:c AS uuid), CAST(:u AS uuid), CAST(:customer AS uuid), :ctype, :cvat, 'draft', CAST(:source AS uuid),
                    CAST(CAST(:order_date AS text) AS date), CAST(CAST(:delivery AS text) AS date), :currency, :yref, :oref, :marking, :notes,
                    CAST(:dims AS jsonb), :subtotal, :vat, :total)
            RETURNING id
          """),
          {
            "c": str(company_id),
            "u": str(user_id),
            "customer": str(input_["customer_id"]),
            "ctype": customer["customer_type"],
            "cvat": customer.get("vat_number_validated") or False,
            "source": source_invoice_id,
            "order_date": input_.get("order_date") or today_iso_stockholm(),
            "delivery": input_.get("requested_delivery_date"),
            "currency": input_.get("currency") or "SEK",
            "yref": input_.get("your_reference"),
            "oref": input_.get("our_reference"),
            "marking": input_.get("invoice_marking"),
            "notes": input_.get("notes"),
            "dims": json.dumps(input_.get("default_dimensions") or {}),
            "subtotal": _numeric(lines.totals["subtotal"]),
            "vat": _numeric(lines.totals["vat_amount"]),
            "total": _numeric(lines.totals["total"]),
          },
        )
      ).scalar_one()
  except DBAPIError as e:
    return fail_db(e)

  try:
    async with session.begin_nested():
      for row in lines.rows:
        await session.execute(_ITEM_INSERT, _insert_row(row, company_id, header_id))
  except DBAPIError as e:
    await _delete_order(session, header_id)
    return fail_db(e)

  # Non-fatal: an unnumbered order is still usable and gets numbered on the next write (the RPC is idempotent).
  try:
    await ensure_sales_order_number(session, company_id, header_id)
  except RuntimeError:
    pass

  return await load_sales_order(session, company_id, str(header_id))


async def _delete_order(session: AsyncSession, order_id: Any, company_id: Any = None) -> None:
  company_filter = " AND company_id = CAST(:c AS uuid)" if company_id is not None else ""
  try:
    async with session.begin_nested():
      await session.execute(text(f"DELETE FROM sales_orders WHERE id = CAST(:id AS uuid){company_filter}"), {"id": str(order_id), "c": str(company_id)})
  except DBAPIError:
    pass


def _map_pg(error: DBAPIError) -> ServiceResult:
  code = code_from_pg_error(error)
  return fail(code) if code else fail_db(error)


async def has_open_invoices(session: AsyncSession, company_id: Any, order_id: str) -> tuple[bool | None, Exception | None]:
  """Progress-aware existence check reused by transitions and delivery: (open, db_error)."""
  invoiced, error = await fetch_invoiced_quantities(session, [order_id])
  if error is not None or invoiced is None:
    return None, error
  if any(qty > 0 for qty in invoiced.values()):
    return True, None
  # Zero-quantity links still tie the invoice to the order; count header links too.
  try:
    async with session.begin_nested():
      count = (
        await session.execute(
          text("""
            SELECT count(*) FROM invoices WHERE company_id = CAST(:c AS uuid) AND sales_order_id = CAST(:o AS uuid)
               AND status NOT IN ('cancelled', 'credited')
          """),
          {"c": str(company_id), "o": order_id},
        )
      ).scalar_one()
  except DBAPIError as e:
    return None, e
  return count > 0, None


async def update_sales_order(session: AsyncSession, *, company_id: Any, order_id: str, input_: Mapping[str, Any]) -> ServiceResult:
  """Full replace of header + lines while draft or confirmed. Lines are matched by id so a confirmed order keeps
  delivered/invoiced history on the lines that survive. `input_` holds only the keys the request carried."""
  current = await load_sales_order(session, company_id, order_id)
  if not current.ok:
    return current
  order = current.order or {}
  if order["status"] not in _EDITABLE_STATUSES:
    return fail("SALES_ORDER_NOT_EDITABLE", {"status": order["status"]})

  customer_changed = "customer_id" in input_ and input_["customer_id"] != order.get("customer_id")
  currency_changed = "currency" in input_ and input_["currency"] != order.get("currency")
  if customer_changed or currency_changed:
    is_open, error = await has_open_invoices(session, company_id, order_id)
    if error is not None:
      return fail_db(error)
    if is_open:
      return fail("SALES_ORDER_HAS_INVOICES", {"field": "customer_id" if customer_changed else "currency"})

  customer_id = input_.get("customer_id") or order.get("customer_id")
  if not customer_id:
    return fail("SALES_ORDER_CUSTOMER_MISSING")
  customer, failure = await _load_customer(session, company_id, customer_id)
  if failure is not None:
    return failure
  assert customer is not None

  existing = {str(i["id"]): i for i in order.get("items") or []}
  line_inputs = input_.get("items")
  if line_inputs is None:
    line_inputs = [
      {
        k: i.get(k)
        for k in (
          "id",
          "line_type",
          "description",
          "quantity",
          "unit",
          "unit_price",
          "discount_percent",
          "vat_rate",
          "article_id",
          "revenue_account",
          "dimensions",
        )
      }
      for i in order.get("items") or []
    ]
  # Always re-validate against the customer's CURRENT VAT rules, even for a header-only save.
  lines = normalize_sales_order_lines(line_inputs, customer)
  if not lines.ok:
    return fail(lines.code or "INVOICE_CREATE_VAT_RULE_VIOLATION", lines.details)
  rows = lines.rows if "items" in input_ and input_["items"] is not None else None
  totals = lines.totals

  if rows is not None:
    incoming_ids = {str(r["id"]) for r in rows if r.get("id")}
    for item_id in incoming_ids:
      if item_id not in existing:
        return fail("SALES_ORDER_LINE_NOT_FOUND", {"sales_order_item_id": item_id})
    for row in rows:
      if not row.get("id"):
        continue
      prev = existing[str(row["id"])]
      if qty_greater(prev.get("delivered_qty"), row["quantity"]):
        return fail("SALES_ORDER_OVER_DELIVERED", {"sales_order_item_id": row["id"], "delivered_qty": prev.get("delivered_qty")})
      if qty_greater(prev.get("invoiced_qty") or 0, row["quantity"]):
        return fail("SALES_ORDER_QUANTITY_BELOW_INVOICED", {"sales_order_item_id": row["id"], "invoiced_qty": prev.get("invoiced_qty")})
    for prev in existing.values():
      if str(prev["id"]) in incoming_ids:
        continue
      if to_double(prev.get("delivered_qty") or 0) > 0 or to_double(prev.get("invoiced_qty") or 0) > 0:
        return fail("SALES_ORDER_LINE_LOCKED", {"sales_order_item_id": prev["id"]})

  # An omitted field leaves the column untouched (undefined keys are dropped by JSON serialisation).
  sets: dict[str, Any] = {
    "customer_type_snapshot": customer["customer_type"],
    "customer_vat_validated_snapshot": customer.get("vat_number_validated") or False,
    "subtotal": _numeric(totals["subtotal"]),
    "vat_amount": _numeric(totals["vat_amount"]),
    "total": _numeric(totals["total"]),
  }
  for key in (
    "customer_id",
    "order_date",
    "requested_delivery_date",
    "currency",
    "your_reference",
    "our_reference",
    "invoice_marking",
    "notes",
    "default_dimensions",
  ):
    if key in input_:
      sets[key] = json.dumps(input_[key]) if key == "default_dimensions" else input_[key]
  casts = {"customer_id": "uuid", "order_date": "date", "requested_delivery_date": "date", "default_dimensions": "jsonb"}
  # Through text: asyncpg types a bare CAST(:p AS date) parameter as a date object, the wire value is a string.
  assignments = ", ".join(f"{k} = CAST(CAST(:{k} AS text) AS {casts[k]})" if k in casts else f"{k} = :{k}" for k in sets)
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"UPDATE sales_orders SET {assignments} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
        {**sets, "id": order_id, "c": str(company_id)},
      )
  except DBAPIError as e:
    return fail_db(e)

  if rows is not None:
    keep = {str(r["id"]) for r in rows if r.get("id")}
    to_delete = [item_id for item_id in existing if item_id not in keep]
    try:
      async with session.begin_nested():
        if to_delete:
          await session.execute(
            text("DELETE FROM sales_order_items WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)"),
            {"ids": to_delete, "c": str(company_id)},
          )
    except DBAPIError as e:
      return _map_pg(e)
    for row in rows:
      if not row.get("id"):
        continue
      values = _insert_row(row, company_id, order_id)
      try:
        async with session.begin_nested():
          await session.execute(
            text("""
              UPDATE sales_order_items SET sort_order = :sort_order, line_type = :line_type, description = :description, quantity = :quantity,
                     unit = :unit, unit_price = :unit_price, discount_percent = :discount_percent, vat_rate = :vat_rate, line_total = :line_total,
                     article_id = CAST(:article_id AS uuid), revenue_account = :revenue_account, dimensions = CAST(:dimensions AS jsonb)
               WHERE id = CAST(:id AS uuid) AND company_id = CAST(:company_id AS uuid)
            """),
            {**values, "id": str(row["id"])},
          )
      except DBAPIError as e:
        return _map_pg(e)
    inserts = [_insert_row(r, company_id, order_id) for r in rows if not r.get("id")]
    if inserts:
      try:
        async with session.begin_nested():
          for values in inserts:
            await session.execute(_ITEM_INSERT, values)
      except DBAPIError as e:
        return _map_pg(e)

  return await load_sales_order(session, company_id, order_id)
