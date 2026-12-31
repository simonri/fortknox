"""The shapes of the WooCommerce integration (port of src/extensions/general/woocommerce/types.ts). A woocommerce_connections
row is the PostgREST-shaped dict api.bookkeeping.rows.pg_row answers. The order types are the wc/v3 REST API's JSON, in its own
keys."""

from typing import Any, NotRequired, TypedDict

MAX_BACKFILL_YEARS = 3
"""How far back an explicit backfill (POST /backfill) may reach: far enough to cover the years anyone still books, short enough
that a mistyped year cannot ask for an unbounded scan (wc/v3 has no history limit of its own)."""

KEY_SUFFIX_LENGTH = 7
"""How many trailing characters of the consumer key the store's admin shows: WooCommerce stores truncated_key =
substr($consumer_key, -7) when it mints a key and lists it under REST API keys as "Consumer key ending in". Typing them proves
control of the store after the wc-auth handshake (POST /verify-store)."""


class SkippedCurrencyOrder(TypedDict):
  """An order the sync skipped because its currency could not be resolved, kept until a later sync imports it
  (skipped_orders.py)."""

  order_id: int
  """wc/v3 order id."""
  order_number: str
  """Display order number (plugins can renumber)."""
  order_date: str | None
  """Order creation date (YYYY-MM-DD, UTC), None when the store sent none."""
  currency: str
  """The currency value exactly as the store sent it, truncated."""
  first_seen_at: str
  last_seen_at: str


class SkippedOrdersStatus(TypedDict):
  """The skipped list as GET /status hands it to the panel."""

  count: int
  """Exact number of skipped orders still missing."""
  orders: list[SkippedCurrencyOrder]
  """The oldest of them, bounded (SKIPPED_ORDERS_STATUS_LIMIT)."""


class WooTax(TypedDict):
  id: int
  total: str


class WooRefundSummary(TypedDict):
  id: int
  reason: str
  total: str


class WooBilling(TypedDict, total=False):
  first_name: str
  last_name: str
  company: str
  email: str
  address_1: str
  """Street lines, postal code and city; a customer created from the order gets them."""
  address_2: str
  postcode: str
  city: str
  country: str
  """ISO 3166-1 alpha-2 (e.g. 'SE'); drives the 0%-sale export/EU hint."""


class WooLineItem(TypedDict):
  id: int
  name: str
  quantity: float
  total: str
  """Line net total after discounts, excl. tax."""
  total_tax: str
  taxes: NotRequired[list[WooTax]]


class WooTaxLine(TypedDict):
  rate_id: int
  rate_percent: NotRequired[float]
  label: NotRequired[str]
  tax_total: str
  shipping_tax_total: str


class WooShippingLine(TypedDict):
  method_title: NotRequired[str]
  total: str
  total_tax: str
  taxes: NotRequired[list[WooTax]]


class WooFeeLine(TypedDict):
  name: NotRequired[str]
  total: str
  total_tax: str
  taxes: NotRequired[list[WooTax]]


class WooMetaData(TypedDict):
  key: str
  value: Any


class WooOrder(TypedDict):
  """Minimal wc/v3 order shape consumed by the feed. All money fields are strings in the order's `currency`; every date has a
  `_gmt` twin and the feed only ever reads the `_gmt` variants (store-local dates shift with DST). The optional fields always
  ride along in the payload, but hardened stores and old WC versions can serve partial ones."""

  id: int
  number: str
  """Display order number; usually the id, but plugins can renumber."""
  status: str
  currency: str
  total: str
  """Grand total actually charged (gross, incl. tax and shipping)."""
  total_tax: str
  prices_include_tax: bool
  date_created_gmt: str
  date_modified_gmt: str
  date_paid_gmt: str | None
  """Set when payment completed; drives is_paid and the paid date."""
  payment_method: str
  payment_method_title: str
  transaction_id: str
  """Gateway charge reference; join key for later gateway-side reconciliation."""
  refunds: list[WooRefundSummary]
  """Summary of refunds against this order; totals are negative strings."""
  billing: NotRequired[WooBilling]
  line_items: NotRequired[list[WooLineItem]]
  tax_lines: NotRequired[list[WooTaxLine]]
  shipping_lines: NotRequired[list[WooShippingLine]]
  fee_lines: NotRequired[list[WooFeeLine]]
  """Payment surcharges / plugin fees; part of order.total like shipping."""
  meta_data: NotRequired[list[WooMetaData]]


class WooRefundLineItem(TypedDict):
  id: int
  name: NotRequired[str]
  quantity: NotRequired[float]
  total: str
  total_tax: str
  taxes: NotRequired[list[WooTax]]


class WooRefund(TypedDict):
  """wc/v3 order-refund shape (GET /orders/{id}/refunds)."""

  id: int
  amount: str
  """Refund amount as a positive string."""
  reason: str
  date_created_gmt: str
  line_items: NotRequired[list[WooRefundLineItem]]
  """Per-line refund allocation with NEGATIVE totals, present when the merchant refunded specific lines. Amount-only refunds
  ship an empty array; the sync then prorates VAT from the parent order's breakdown."""
