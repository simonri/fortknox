"""src/lib/sales-orders/create-invoice-from-order.ts (ported early by invoicing.api.02): an unnumbered DRAFT kundfaktura
from a confirmed order.

Goes through build_invoice_write_data like every other invoice, so booking stays in the engine when the draft is later
sent. Each invoice line carries sales_order_item_id; the order's invoiced quantity is derived from those links and the
DB trigger refuses over-invoicing even under a race. Quantities are the TS's doubles (progress.round_qty).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import invoice_due_date, today_iso_stockholm
from api.customers.invoice_defaults import invoice_marking_for_new_invoice, your_reference_for_new_invoice
from api.invoices import build_invoice_write
from api.invoices.consumer_credit import consumer_invoice_terms
from api.invoices.drafts import insert_invoice_items
from api.invoices.due_date import load_invoice_terms
from api.invoices.insert_row import insert_returning
from api.invoices.rows import select_one
from api.sales_orders.load import load_sales_order
from api.sales_orders.progress import qty_greater, round_qty
from api.sales_orders.result import ServiceResult, code_from_pg_error, fail, fail_db


@dataclass(slots=True)
class PickedLine:
  item: Mapping[str, Any]
  quantity: float


def _f(value: Any) -> float:
  return float(value) if value is not None else 0.0


def _remaining_of(item: Mapping[str, Any]) -> float:
  remaining = item.get("remaining_qty")
  if isinstance(remaining, int | float) and not isinstance(remaining, bool):
    return round_qty(remaining)
  return max(0, round_qty(_f(item.get("quantity")) - round_qty(_f(item.get("invoiced_qty")))))


def pick_lines(order: Mapping[str, Any], input_: Mapping[str, Any]) -> tuple[list[PickedLine] | None, ServiceResult | None]:
  """Which order lines (and how much of each) go on the invoice. Explicit picks win (duplicates for the same line are
  summed); otherwise `mode` selects: remaining (default) or delivered (delivered_qty - invoiced_qty)."""
  items = [i for i in order.get("items") or [] if i.get("line_type") != "text"]
  by_id = {str(i["id"]): i for i in items}
  picked: list[PickedLine] = []

  lines = input_.get("lines") or []
  if lines:
    requested: dict[str, float] = {}
    for line in lines:
      key = str(line["sales_order_item_id"])
      requested[key] = round_qty(requested.get(key, 0) + _f(line["quantity"]))
    for item_id, quantity in requested.items():
      item = by_id.get(item_id)
      if item is None:
        return None, fail("SALES_ORDER_LINE_NOT_FOUND", {"sales_order_item_id": item_id})
      remaining = _remaining_of(item)
      if qty_greater(quantity, remaining):
        return None, fail("SALES_ORDER_OVER_INVOICED", {"sales_order_item_id": item["id"], "remaining_qty": remaining, "requested_qty": quantity})
      if quantity > 0:
        picked.append(PickedLine(item, quantity))
  else:
    mode = input_.get("mode") or "remaining"
    for item in items:
      invoiced = round_qty(_f(item.get("invoiced_qty")))
      remaining = _remaining_of(item)
      qty = max(0, min(remaining, round_qty(_f(item.get("delivered_qty")) - invoiced))) if mode == "delivered" else remaining
      if qty > 0:
        picked.append(PickedLine(item, qty))

  if not picked:
    return None, fail("SALES_ORDER_NOTHING_TO_INVOICE")
  return picked, None


def delivery_date_for(picked: list[PickedLine]) -> str | None:
  """Leveransdatum (ML 17 kap 24 § p.7; the FX anchor per ML 8 kap 21-23 §): the latest per-line delivery date over the
  covered lines, only when every covered quantity has been delivered."""
  latest: str | None = None
  for p in picked:
    undelivered_invoiceable = round_qty(_f(p.item.get("delivered_qty")) - round_qty(_f(p.item.get("invoiced_qty"))))
    if qty_greater(p.quantity, undelivered_invoiceable):
      return None
    line_date = p.item.get("last_delivery_date")
    if not line_date:
      return None
    if latest is None or line_date > latest:
      latest = line_date
  return latest


async def create_invoice_from_sales_order(session: AsyncSession, *, company_id: Any, user_id: Any, order_id: str, input_: Mapping[str, Any]) -> ServiceResult:
  """The draft invoice (`extra['invoice']`) and the reloaded order, or the failure."""
  current = await load_sales_order(session, company_id, order_id)
  if not current.ok:
    return current
  order = current.order or {}
  if order["status"] != "confirmed":
    return fail("SALES_ORDER_INVALID_STATE", {"status": order["status"], "action": "invoice"})
  if not order.get("customer_id"):
    return fail("SALES_ORDER_CUSTOMER_MISSING")

  picked, failure = pick_lines(order, input_)
  if failure is not None:
    return failure
  assert picked is not None

  # Raw customer row for the builder (the embed on the order is masked).
  try:
    async with session.begin_nested():
      customer = await select_one(
        session,
        "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": str(order["customer_id"]), "c": str(company_id)},
      )
  except DBAPIError:
    customer = None
  if customer is None:
    return fail("CUSTOMER_NOT_FOUND", {"customerId": order["customer_id"]})

  if order.get("customer_type_snapshot") and (
    order["customer_type_snapshot"] != customer["customer_type"]
    or bool(order.get("customer_vat_validated_snapshot") or False) != bool(customer.get("vat_number_validated") or False)
  ):
    return fail(
      "SALES_ORDER_CUSTOMER_VAT_CHANGED",
      {
        "snapshot": {"customer_type": order["customer_type_snapshot"], "vat_number_validated": order.get("customer_vat_validated_snapshot") or False},
        "current": {"customer_type": customer["customer_type"], "vat_number_validated": customer.get("vat_number_validated") or False},
      },
    )

  invoice_date = input_.get("invoice_date") or today_iso_stockholm()
  due_date = input_.get("due_date")
  if not due_date:
    terms = await load_invoice_terms(session, company_id, customer.get("default_payment_terms"))
    due_date = invoice_due_date(invoice_date, consumer_invoice_terms(terms, customer.get("customer_type"), invoice_date))
  delivery_date = delivery_date_for(picked)

  picked_by_id = {str(p.item["id"]): p for p in picked}
  items: list[dict[str, Any]] = []
  for line in sorted(order.get("items") or [], key=lambda i: i["sort_order"]):
    if line.get("line_type") == "text":
      items.append({"line_type": "text", "description": line["description"], "quantity": 0, "unit": "", "unit_price": 0})
      continue
    pick = picked_by_id.get(str(line["id"]))
    if pick is None:
      continue
    items.append(
      {
        "line_type": "product",
        "description": line["description"],
        "quantity": pick.quantity,
        "unit": line.get("unit"),
        "unit_price": line.get("unit_price"),
        "discount_percent": line["discount_percent"] if _f(line.get("discount_percent")) > 0 else None,
        "vat_rate": line.get("vat_rate"),
        "article_id": line.get("article_id"),
        "revenue_account": line.get("revenue_account"),
        "sales_order_item_id": line["id"],
        "dimensions": line.get("dimensions"),
      }
    )

  build_input: dict[str, Any] = {
    "customer_id": customer["id"],
    "invoice_date": invoice_date,
    "due_date": due_date,
    "delivery_date": delivery_date,
    "currency": order["currency"],
    "default_dimensions": order.get("default_dimensions") or {},
    "items": items,
  }
  # undefined keys stay absent: an order without references, marking or number leaves them out.
  # The order's Er referens, else the card's Fakturareferens (crm#1200).
  your_reference = your_reference_for_new_invoice(order.get("your_reference"), customer)
  if your_reference is not None:
    build_input["your_reference"] = your_reference
  if order.get("our_reference") is not None:
    build_input["our_reference"] = order["our_reference"]
  # The order's Märkning (its offert's or proforma's, or set on the order), else the card's.
  invoice_marking = invoice_marking_for_new_invoice(order.get("invoice_marking"), customer)
  if invoice_marking is not None:
    build_input["invoice_marking"] = invoice_marking
  if order.get("order_number"):
    build_input["notes"] = f"Kundorder {order['order_number']}"

  build = await build_invoice_write.build_invoice_write_data(session, company_id=company_id, customer=customer, document_type="invoice", input_=build_input)
  if not build.ok:
    if build.db_error is not None:
      return fail_db(build.db_error)
    return fail(build.code or "INVOICE_CREATE_INSERT_FAILED", build.details)
  # Fail closed on a missing Riksbanken rate, like convert_to_invoice: a NULL rate would book the foreign amount 1:1.
  if order["currency"] != "SEK" and build.invoice_fields.get("exchange_rate") is None:
    return fail("SALES_ORDER_INVOICE_FX_RATE_UNAVAILABLE", {"currency": order["currency"]})

  try:
    async with session.begin_nested():
      invoice = await insert_returning(
        session,
        "invoices",
        {
          "user_id": str(user_id),
          "company_id": str(company_id),
          "invoice_number": None,
          "status": "draft",
          "sales_order_id": order_id,
          **build.invoice_fields,
        },
      )
  except DBAPIError as e:
    return fail_db(e)

  try:
    async with session.begin_nested():
      await insert_invoice_items(session, invoice["id"], build.items)
  except DBAPIError as e:
    # Unnumbered draft: a hard delete leaves no F-series gap.
    try:
      async with session.begin_nested():
        await session.execute(text("DELETE FROM invoice_items WHERE invoice_id = CAST(:id AS uuid)"), {"id": invoice["id"]})
        await session.execute(text("DELETE FROM invoices WHERE id = CAST(:id AS uuid)"), {"id": invoice["id"]})
    except DBAPIError:
      pass
    code = code_from_pg_error(e)
    return fail(code) if code else fail_db(e)

  reloaded = await load_sales_order(session, company_id, order_id)
  if not reloaded.ok:
    return reloaded
  return ServiceResult(ok=True, order=reloaded.order, extra={"invoice": invoice})
