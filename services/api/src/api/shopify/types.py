"""The shapes of the Shopify integration (port of src/extensions/general/shopify/types.ts). A shopify_connections row is
the PostgREST-shaped dict api.bookkeeping.rows.pg_row answers. The order types are the GraphQL Admin API's JSON, in its own
keys; all timestamps are ISO 8601 UTC with a Z suffix."""

from dataclasses import dataclass
from typing import NotRequired, TypedDict

MAX_BACKFILL_YEARS = 3
"""How far back an explicit backfill (POST /backfill) may reach: far enough to cover the years anyone still books, short
enough that a mistyped year cannot ask for an unbounded scan. Shopify itself only returns orders older than 60 days to apps
holding the read_all_orders scope; a backfill past that on a read_orders-only app comes back empty, not as an error."""


class ShopifyMoney(TypedDict):
  amount: str
  """A decimal string in major units for every currency (also zero-decimal ones like JPY): never divide by 100."""
  currencyCode: str


class ShopifyMoneyBag(TypedDict):
  """GraphQL MoneyBag, shop-currency side only."""

  shopMoney: ShopifyMoney


class ShopifyRefund(TypedDict):
  legacyResourceId: str
  createdAt: str
  totalRefundedSet: ShopifyMoneyBag


class ShopifyTaxLine(TypedDict):
  """One tax charged on the order or on one of its parts."""

  ratePercentage: float | None
  """Rate as a percent (25.0); None on legacy rows where Shopify omits it."""
  priceSet: ShopifyMoneyBag


class ShopifyLineItem(TypedDict):
  name: str
  quantity: int
  discountedTotalSet: ShopifyMoneyBag
  """Line total after line-level discounts (cart-level discount allocations are NOT subtracted). Includes tax iff the
  order's taxesIncluded is true."""
  taxLines: list[ShopifyTaxLine]
  requiresShipping: NotRequired[bool]
  """False for digital products and services. Optional so a row without it reads as "may ship"."""


class ShopifyShippingLine(TypedDict):
  title: str | None
  discountedPriceSet: ShopifyMoneyBag
  """Shipping price after discounts; includes tax iff taxesIncluded."""
  taxLines: list[ShopifyTaxLine]


class ShopifyPageInfo(TypedDict):
  hasNextPage: bool


class ShopifyLineItems(TypedDict):
  pageInfo: ShopifyPageInfo
  nodes: list[ShopifyLineItem]


class ShopifyShippingLines(TypedDict):
  pageInfo: ShopifyPageInfo
  nodes: list[ShopifyShippingLine]


class ShopifyAddress(TypedDict):
  countryCodeV2: str | None


class ShopifyOrder(TypedDict):
  legacyResourceId: str
  """Numeric order id as a string; stable join key for external_id."""
  name: str
  """Display name incl. the # prefix (e.g. "#1042"); plugins can renumber."""
  test: bool
  """Test-gateway order (dev stores, Bogus Gateway); never real revenue."""
  createdAt: str
  """When the order was created in Shopify; the row's order_date."""
  processedAt: str
  """When payment was captured; the row's paid_date."""
  updatedAt: str
  displayFinancialStatus: str | None
  cancelledAt: str | None
  """When the order was cancelled in Shopify. A cancelled order's row gets the status 'cancelled' (the Orders page shows it
  as Avbruten), whatever its financial status."""
  paymentGatewayNames: list[str]
  """Gateway display names; the booking dialog's payment-method map key."""
  taxesIncluded: bool
  """Whether the store's prices include tax. Governs how line/shipping totals decompose into net + tax."""
  totalPriceSet: ShopifyMoneyBag
  """Grand total actually charged (gross, incl. tax and shipping)."""
  taxLines: list[ShopifyTaxLine]
  """Per-rate tax charged on the whole order; the vat_breakdown source."""
  shippingAddress: NotRequired[ShopifyAddress | None]
  """The shipping address's country code, nothing else from the address. None when the order ships nowhere (digital goods,
  local pickup) or the store withholds addresses from the app (protected customer data); absent when the run stopped asking
  after such a refusal."""
  billingAddress: NotRequired[ShopifyAddress | None]
  """The billing address's country code, read only for an order with nothing to ship (#98); None/absent exactly as
  shippingAddress (same protected field, same grant)."""
  lineItems: ShopifyLineItems
  """First page of line items; hasNextPage means the snapshot is incomplete."""
  shippingLines: ShopifyShippingLines
  refunds: list[ShopifyRefund]


@dataclass(frozen=True, slots=True)
class ShopifyShopInfo:
  """Shop metadata read at connect time."""

  name: str | None
  currency: str | None
  """ISO 4217 shop currency."""
