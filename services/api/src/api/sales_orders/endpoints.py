"""Kundorder routes (ports of src/app/api/sales-orders/**, invoicing.api.02), mounted at their paths minus /api:

GET    /sales-orders                       the company's orders with lines and derived progress
POST   /sales-orders                       create a draft order with lines
GET    /sales-orders/{id}                  one order with lines and derived quantities
PATCH  /sales-orders/{id}                  edit header and/or replace lines (draft or confirmed)
DELETE /sales-orders/{id}                  hard delete a draft or cancelled order no invoice was created from
POST   /sales-orders/{id}/transition       confirm | cancel | reopen
POST   /sales-orders/{id}/deliver          register cumulative delivered quantities
POST   /sales-orders/{id}/create-invoice   an unnumbered draft kundfaktura for the picked lines
"""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_row
from api.common.api_schemas.tail import (
  CreateInvoiceFromSalesOrderSchema,
  CreateSalesOrderSchema,
  RegisterSalesOrderDeliverySchema,
  SalesOrderListQuerySchema,
  SalesOrderTransitionSchema,
  UpdateSalesOrderSchema,
)
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import zod_output
from api.customers.protect_personal_number import mask_embedded_customer
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.sales_orders.create_invoice import create_invoice_from_sales_order
from api.sales_orders.load import decorate, fetch_invoiced_quantities, load_sales_order, load_sales_order_source_document
from api.sales_orders.register_delivery import register_sales_order_delivery
from api.sales_orders.result import code_from_pg_error, service_failure_response
from api.sales_orders.transitions import transition_sales_order
from api.sales_orders.write import create_sales_order, has_open_invoices, update_sales_order

router = APIRouter(tags=["sales-orders"])


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


@router.get("/sales-orders", summary="List sales orders", response_model=None)
@with_route_context("sales_order.list")
async def list_sales_orders(request: Request, ctx: RouteContext) -> Response:
  """The company's kundorder with customer, lines and the derived delivery/invoicing progress. Filters: status,
  customer_id, q (order number; customer names are matched client-side over the embedded customer)."""
  try:
    query = zod_output(validate_query(request.query_params, SalesOrderListQuerySchema, log=ctx.log, operation="sales_order.list"))
  except ValidationFailed as failed:
    return failed.response

  filters = ["so.company_id = CAST(:c AS uuid)"]
  values: dict[str, Any] = {"c": str(ctx.company_id)}
  if query.get("status"):
    filters.append("so.status = :status")
    values["status"] = query["status"]
  if query.get("customer_id"):
    filters.append("so.customer_id = CAST(:cu AS uuid)")
    values["cu"] = query["customer_id"]
  if query.get("q"):
    filters.append("so.order_number ILIKE :q")
    values["q"] = f"%{query['q']}%"
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text(f"""
              SELECT so.*,
                     (SELECT jsonb_build_object('id', cu.id, 'name', cu.name, 'customer_number', cu.customer_number, 'customer_type', cu.customer_type)
                        FROM customers cu WHERE cu.id = so.customer_id) AS customer,
                     COALESCE((SELECT json_agg(to_jsonb(soi) ORDER BY soi.sort_order, soi.id) FROM sales_order_items soi
                                WHERE soi.sales_order_id = so.id), '[]'::json) AS items
                FROM sales_orders so WHERE {" AND ".join(filters)}
               ORDER BY so.order_date DESC, so.created_at DESC, so.id
            """),
            values,
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  orders = [pg_row(r) for r in rows]

  invoiced, error = await fetch_invoiced_quantities(ctx.session, [str(o["id"]) for o in orders])
  if error is not None or invoiced is None:
    return error_response(error, ctx.log, request_id=ctx.request_id)
  return _json({"data": [decorate(mask_embedded_customer(o), invoiced) for o in orders]})


@router.post("/sales-orders", summary="Create a sales order", response_model=None)
@with_route_context("sales_order.create", require_write=True)
async def create_order(request: Request, ctx: RouteContext) -> Response:
  try:
    input_ = zod_output(await validate_body(request, CreateSalesOrderSchema, log=ctx.log, operation="sales_order.create"))
  except ValidationFailed as failed:
    return failed.response
  result = await create_sales_order(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, input_=input_)
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  return _json({"data": result.order}, 201)


@router.get("/sales-orders/{order_id}", summary="Get a sales order", response_model=None)
@with_route_context("sales_order.get")
async def get_order(ctx: RouteContext, order_id: str) -> Response:
  """One order with lines and derived quantities, and the proforma or offert it was created from (source_document)."""
  result = await load_sales_order(ctx.session, ctx.company_id, order_id)
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  order = result.order or {}
  # The row is a pointer, not the order: a failed read leaves it out.
  source_document, error = await load_sales_order_source_document(ctx.session, ctx.company_id, order.get("source_invoice_id"))
  if error is not None:
    ctx.log.warning("sales order source document read failed", orderId=order_id, error=repr(error))
  return _json({"data": {**order, "source_document": source_document}})


@router.patch("/sales-orders/{order_id}", summary="Update a sales order", response_model=None)
@with_route_context("sales_order.update", require_write=True)
async def update_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  try:
    input_ = zod_output(await validate_body(request, UpdateSalesOrderSchema, log=ctx.log, operation="sales_order.update"))
  except ValidationFailed as failed:
    return failed.response
  result = await update_sales_order(ctx.session, company_id=ctx.company_id, order_id=order_id, input_=input_)
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  return _json({"data": result.order})


@router.delete("/sales-orders/{order_id}", summary="Delete a draft or cancelled sales order", response_model=None)
@with_route_context("sales_order.delete", require_write=True)
async def delete_order(ctx: RouteContext, order_id: str) -> Response:
  """Orders never book and carry no sequence obligation, so nothing is lost; the RESTRICT FKs make a linked order
  undeletable at the DB level regardless."""
  current = await load_sales_order(ctx.session, ctx.company_id, order_id)
  if not current.ok:
    return service_failure_response(current, ctx.log, ctx.request_id)
  status = (current.order or {})["status"]
  if status not in ("draft", "cancelled"):
    return error_response_from_code("SALES_ORDER_INVALID_STATE", ctx.log, request_id=ctx.request_id, details={"status": status, "action": "delete"})
  is_open, error = await has_open_invoices(ctx.session, ctx.company_id, order_id)
  if error is not None:
    return error_response(error, ctx.log, request_id=ctx.request_id)
  if is_open:
    return error_response_from_code("SALES_ORDER_HAS_INVOICES", ctx.log, request_id=ctx.request_id)

  # Status in the predicate: a concurrent confirm between the read above and this delete must not remove a confirmed
  # order.
  try:
    async with ctx.session.begin_nested():
      deleted = (
        await ctx.session.execute(
          text("""
            DELETE FROM sales_orders WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status IN ('draft', 'cancelled')
            RETURNING id
          """),
          {"id": order_id, "c": str(ctx.company_id)},
        )
      ).all()
  except DBAPIError as e:
    # A makulerad (cancelled) invoice still references the order: the RESTRICT FK is the authority.
    code = code_from_pg_error(e)
    if code:
      return error_response_from_code(code, ctx.log, request_id=ctx.request_id)
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if not deleted:
    return error_response_from_code(
      "SALES_ORDER_INVALID_STATE", ctx.log, request_id=ctx.request_id, details={"action": "delete", "reason": "status changed concurrently"}
    )
  return _json({"data": {"id": order_id, "deleted": True}})


@router.post("/sales-orders/{order_id}/transition", summary="Confirm, cancel or reopen a sales order", response_model=None)
@with_route_context("sales_order.transition", require_write=True)
async def transition_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  try:
    input_ = zod_output(await validate_body(request, SalesOrderTransitionSchema, log=ctx.log, operation="sales_order.transition"))
  except ValidationFailed as failed:
    return failed.response
  result = await transition_sales_order(ctx.session, company_id=ctx.company_id, order_id=order_id, action=input_["action"])
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  return _json({"data": result.order})


@router.post("/sales-orders/{order_id}/deliver", summary="Register delivered quantities", response_model=None)
@with_route_context("sales_order.deliver", require_write=True)
async def deliver_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  try:
    input_ = zod_output(await validate_body(request, RegisterSalesOrderDeliverySchema, log=ctx.log, operation="sales_order.deliver"))
  except ValidationFailed as failed:
    return failed.response
  result = await register_sales_order_delivery(ctx.session, company_id=ctx.company_id, order_id=order_id, input_=input_)
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  return _json({"data": result.order})


@router.post("/sales-orders/{order_id}/create-invoice", summary="Create a draft invoice from a sales order", response_model=None)
@with_route_context("sales_order.create_invoice", require_write=True)
async def create_invoice_from_order(request: Request, ctx: RouteContext, order_id: str) -> Response:
  """An unnumbered DRAFT kundfaktura for the picked (or remaining / delivered) order lines. The user reviews and sends it
  through the normal invoice flow, which books it. Partial invoicing is the point: call again for the rest."""
  try:
    input_ = zod_output(await validate_body(request, CreateInvoiceFromSalesOrderSchema, log=ctx.log, operation="sales_order.create_invoice"))
  except ValidationFailed as failed:
    return failed.response
  result = await create_invoice_from_sales_order(ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, order_id=order_id, input_=input_)
  if not result.ok:
    return service_failure_response(result, ctx.log, ctx.request_id)
  invoice = result.extra["invoice"]

  try:
    await event_bus.emit(event(InvoiceCreated(invoice=invoice, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)
  except Exception:
    pass

  return _json({"data": {"invoice": invoice, "order": result.order}, "invoice_id": invoice["id"]}, 201)
