"""The params of the staged kundorder operations (port of src/lib/pending-operations/schemas/sales-order.ts): the schemas the dashboard's
routes validate with, plus the target order, which a route carries in its URL. Re-parsed at the commit boundary (ASVS V4.5)."""

from typing import Annotated

from api.common.api_schemas.tail import CreateInvoiceFromSalesOrderSchema, CreateSalesOrderSchema, RegisterSalesOrderDeliverySchema, SalesOrderTransitionSchema
from api.common.zod import ZString, uuid

type _SalesOrderId = Annotated[ZString, uuid()]

CreateSalesOrderParamsSchema = CreateSalesOrderSchema


class TransitionSalesOrderParamsSchema(SalesOrderTransitionSchema):
  sales_order_id: _SalesOrderId


class RegisterSalesOrderDeliveryParamsSchema(RegisterSalesOrderDeliverySchema):
  sales_order_id: _SalesOrderId


class CreateInvoiceFromSalesOrderParamsSchema(CreateInvoiceFromSalesOrderSchema):
  sales_order_id: _SalesOrderId
