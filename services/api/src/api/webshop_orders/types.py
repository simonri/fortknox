"""The shapes of the webshop order ingest (port of src/lib/webshop-orders/types.ts, ported early by webshops.api.02)."""

from dataclasses import dataclass
from decimal import Decimal
from typing import NotRequired, TypedDict

from api.common.shared_types import WebshopOrderLineItem, WebshopOrderRowType, WebshopPlatform, WebshopVatBreakdownLine


class WebshopOrderUpsert(TypedDict):
  """Row shape the platform syncs hand to upsert_webshop_orders. Everything the sync knows about one bookable money event; the
  service owns FX enrichment, legacy cross-marking and the frozen-row rules, so none of those fields appear here."""

  platform: WebshopPlatform
  store_scope: str
  store_label: str | None
  connection_id: str | None
  row_type: WebshopOrderRowType
  parent_external_id: str | None
  """external_id of the parent order for refund rows; resolved to parent_order_id by the service (the parent may be in the same
  batch or already in the table from an earlier run). None on order rows."""
  external_id: str
  platform_order_id: str
  order_number: str
  status: str
  is_paid: bool
  order_date: str
  paid_date: str | None
  currency: str
  total: Decimal
  total_tax: Decimal
  vat_breakdown: list[WebshopVatBreakdownLine]
  line_items: list[WebshopOrderLineItem]
  customer_name: str | None
  customer_company: str | None
  customer_email: str | None
  customer_orgnr: str | None
  customer_country: str | None
  """Billing country for WooCommerce; for Shopify the shipping (destination) country, or the billing country when nothing on
  the order ships."""
  customer_address_line1: NotRequired[str | None]
  """The billing address the store sent: WooCommerce order rows. Omitted by the other platforms and by refund rows, stored as
  null."""
  customer_address_line2: NotRequired[str | None]
  customer_postal_code: NotRequired[str | None]
  customer_city: NotRequired[str | None]
  ships_nothing: NotRequired[bool]
  """Shopify: no line of the order needs shipping (digital products, services); a refund row takes its order's. Omitted by the
  other platforms, stored as false."""
  payment_method: str | None
  payment_method_title: str | None
  gateway_reference: str | None
  refunded_total: Decimal


class FirstError(TypedDict):
  message: str
  code: str | None


@dataclass(slots=True)
class WebshopOrderRemovalResult:
  removed: int = 0
  """Rows deleted (unfrozen order rows; unfrozen refund children cascade)."""
  errors: int = 0
  first_error: FirstError | None = None
  """First error encountered, surfaced for the sync summary/logs."""


@dataclass(slots=True)
class WebshopOrderUpsertResult:
  inserted: int = 0
  updated: int = 0
  unchanged: int = 0
  """Existing rows whose incoming payload carried no change."""
  frozen_flagged: int = 0
  """Booked/invoiced rows whose financials drifted remotely; flagged, not updated."""
  cross_marked: int = 0
  """Rows linked to an already-imported legacy transactions feed row."""
  errors: int = 0
  first_error: FirstError | None = None
  """First error encountered, surfaced for the sync summary/logs."""
