"""The Shopify order sync: the store's paid orders and refunds as rich rows in webshop_orders (the Orders page), port of
src/extensions/general/shopify/lib/order-sync.ts.

Row model: only PAID orders import (PAID / PARTIALLY_REFUNDED / REFUNDED; a deliberate difference from the WooCommerce sync,
which also imports unpaid orders for the invoice flow). AUTHORIZED/PENDING orders re-surface via updatedAt once payment captures.
Each refund of a paid order is a separate negative row parented to its order. Rows carry the booking underlag the Admin API
exposes: per-rate VAT, a line-item snapshot, gateway names, and the order's country (order_country_of). Customer fields stay
None (deliberate v1 decision): booking works, and "Skapa faktura" starts without a prefilled customer. Nothing here books
anything (feed-only doctrine, same as the WooCommerce and Stripe feeds).

Rows behind company_settings.bookkeeping_locked_through import too: the page is an order overview, not just a booking queue. The
booking route and the period-lock triggers refuse to BOOK them.

Pagination: one fixed updated_at window per run, walked with Relay cursors (sortKey UPDATED_AT ascending), which are stable across
same-second ties. The persisted cursor is shopify_connections.last_order_synced_at: per page the max updatedAt processed, and
after a fully-listed window the run's start time (a scanned-through watermark, so quiet and empty-first-run stores still rotate
to the back of the cron's oldest-first selection). Re-polled with a 24h overlap; upsert-on-(company_id, external_id) makes
overlaps idempotent. It never advances past failed work: a page with upsert errors caps the persisted cursor just below the
page's first updatedAt, so the next run re-lists exactly the orders whose rows are incomplete. The connect route seeds the cursor
with the connection moment, so the first run starts there; older history is an explicit choice (POST /backfill moves the cursor
back).

Amounts are computed in the TS's doubles (api.money) and leave as Decimal. Every PostgREST write was its own transaction, so the
run commits after each page: an interrupted run keeps what it processed."""

import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.common.dates import today_iso_stockholm
from api.common.js_number import js_parse_float
from api.common.shared_types import WebshopOrderLineItem, WebshopVatBreakdownLine
from api.common.zod import js_trim
from api.logging import Logger
from api.money import from_double, round_ore_double, to_double
from api.shopify import api_client
from api.shopify.credentials import credentials_of
from api.shopify.repository import ShopifyRepository
from api.shopify.types import ShopifyAddress, ShopifyOrder, ShopifyRefund, ShopifyTaxLine
from api.transactions.feed_sync import CursorWindowConnection, resolve_window_start_ms
from api.webshop_orders import ingest
from api.webshop_orders.booking_status import WEBSHOP_ORDER_CANCELLED_STATUS
from api.webshop_orders.order_cron import OrderSyncSummary
from api.webshop_orders.types import WebshopOrderUpsert

_default_log: Logger = structlog.get_logger("shopify/order-sync")

SHOPIFY_IMPORT_SOURCE = "shopify"
"""transactions.import_source the retired feed used; kept for reference."""
_CURSOR_OVERLAP_MS = 24 * 60 * 60 * 1000
"""Cursor re-poll overlap; upsert-on-external_id makes overlaps idempotent."""
_MAX_ORDERS_PER_RUN = 10_000
"""Safety cap on orders per run (matches the Stripe/WooCommerce feeds). The real bound is the caller's deadline; hitting this cap
is logged loudly because a silent cap reads as "covered everything" when it did not. The cursor resumes where a truncated run
stopped."""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_COUNTRY = re.compile(r"[A-Z]{2}")


# STORED-KEY FORMATS. These are persisted to webshop_orders.external_id (and historically to transactions.external_id by the
# retired feed; the cross-mark join depends on the schemes staying byte-identical). Changing a template silently orphans every
# prior row and re-imports the whole feed on the next sync: any change MUST ship a coordinated backfill.
#
# The scope is the store's normalized myshopify.com domain, NOT the connection id, so a disconnect/reconnect of the same store
# keeps every previously imported row deduped. The ids are Shopify's numeric legacyResourceIds, matching the shopify_order_{id}
# convention the MCP agent path already uses (different prefix, so the two paths never collide on the same rows by accident).
def shopify_shop_scope(shop_domain: str) -> str:
  return shop_domain


def shopify_order_external_id(shop_scope: str, order_id: str) -> str:
  return f"shopify_{shop_scope}_order_{order_id}"


def shopify_refund_external_id(shop_scope: str, refund_id: str) -> str:
  return f"shopify_{shop_scope}_refund_{refund_id}"


@dataclass(slots=True)
class ShopifySyncSummary(OrderSyncSummary):
  fetched: int = 0
  """Orders listed from the store (all statuses in the window)."""
  refunds_fetched: int = 0
  """Refund objects seen on qualifying orders in the window."""
  unchanged: int = 0
  frozen_flagged: int = 0
  cross_marked: int = 0
  shipping_country_withheld: bool = False
  """The store withheld addresses (shipping and billing) from the app: this run's rows carry no country. The name predates the
  billing fallback and stays: the panel reads it over the wire."""

  def to_wire(self) -> dict[str, Any]:
    """The summary as the manual routes answer it: the flags only when they are set."""
    return {
      "fetched": self.fetched,
      "refundsFetched": self.refunds_fetched,
      "inserted": self.inserted,
      "updated": self.updated,
      "unchanged": self.unchanged,
      "frozenFlagged": self.frozen_flagged,
      "crossMarked": self.cross_marked,
      "errors": self.errors,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
      **({"shippingCountryWithheld": True} if self.shipping_country_withheld else {}),
    }


def _parse_amount(value: str) -> float | None:
  """Money fields arrive as decimal strings in major units for every currency (GraphQL MoneyV2; zero-decimal currencies like JPY
  included, so never divide by 100). Unparseable input is None so callers can tell a corrupt total (counted + logged) from a
  legitimate zero (silently skipped)."""
  parsed = js_parse_float(value)
  return round_ore_double(parsed) if math.isfinite(parsed) else None


def _total_of(order: ShopifyOrder) -> float | None:
  return _parse_amount(order["totalPriceSet"]["shopMoney"]["amount"])


def order_amount_unparseable(order: ShopifyOrder) -> bool:
  """Whether a qualifying order's total cannot be read as money."""
  return _total_of(order) is None


def _iso_date_of(timestamp: str) -> str:
  """The Swedish calendar day of a Shopify timestamp ("2026-10-31T23:30:00Z"). The order date becomes the verifikat date, its VAT
  period and its FX date: a sale at 00:30 on 1 November in Stockholm belongs to November, not to the UTC day before it (#58). An
  unparseable value keeps its own date part."""
  ms = js_date_parse(timestamp)
  return timestamp.split("T")[0] if ms is None else today_iso_stockholm(_EPOCH + timedelta(milliseconds=ms))


_PAID_STATUSES = frozenset({"PAID", "PARTIALLY_REFUNDED", "REFUNDED"})
"""Financial statuses that mean the order has been paid (possibly later refunded). AUTHORIZED/PENDING/PARTIALLY_PAID orders carry
no settled revenue yet and EXPIRED/VOIDED never will; they re-surface via updatedAt once payment captures. REFUNDED stays IN: a
fully refunded order was still paid, and its refunds land as separate negative rows so the pair nets to zero instead of the gross
silently disappearing."""


def order_qualifies(order: ShopifyOrder) -> bool:
  """Whether an order belongs in the feed: it must have been paid and not be a test-gateway order (dev stores, Bogus Gateway:
  never real revenue)."""
  return not order["test"] and (order["displayFinancialStatus"] or "") in _PAID_STATUSES


_VAT_REMAINDER_TOLERANCE = 0.5
"""Tolerance (in the order's currency) for reconstruction drift. Derived nets (tax / rate) can be a few öre off per rate; anything
inside the tolerance is left for the booking's 3740 residual line instead of fabricating a 0%-sale, and a larger gap means the
data is telling us something real."""


@dataclass(slots=True)
class _Bucket:
  rate: float
  net: float = 0.0
  tax: float = 0.0


def _rate_of(tax_line: ShopifyTaxLine) -> float | None:
  rate = tax_line["ratePercentage"]
  return to_double(rate) if isinstance(rate, int | float | Decimal) and not isinstance(rate, bool) else None


def _vat_buckets(order: ShopifyOrder) -> list[_Bucket]:
  total = _total_of(order)
  if total is None or total == 0:
    return []

  buckets: dict[float, _Bucket] = {}
  for tax_line in order["taxLines"] or []:
    tax = _parse_amount(tax_line["priceSet"]["shopMoney"]["amount"])
    if tax is None or tax == 0:
      continue
    # A charged tax whose rate Shopify does not report cannot be bucketed; a partial breakdown would book too little moms, so
    # refuse the whole breakdown instead.
    rate = _rate_of(tax_line)
    if rate is None or rate <= 0:
      return []
    bucket = buckets.setdefault(rate, _Bucket(rate))
    bucket.net = round_ore_double(bucket.net + tax / (rate / 100))
    bucket.tax = round_ore_double(bucket.tax + tax)

  breakdown = sorted(buckets.values(), key=lambda b: -b.rate)
  covered = 0.0
  for bucket in breakdown:
    covered = covered + bucket.net + bucket.tax
  remainder = round_ore_double(total - round_ore_double(covered))
  if remainder < -_VAT_REMAINDER_TOLERANCE:
    return []
  if remainder > _VAT_REMAINDER_TOLERANCE:
    breakdown.append(_Bucket(0.0, net=remainder))
  return breakdown


def _breakdown_lines(buckets: Sequence[_Bucket]) -> list[WebshopVatBreakdownLine]:
  return [{"rate": from_double(b.rate), "net": from_double(b.net), "tax": from_double(b.tax)} for b in buckets]


def build_vat_breakdown(order: ShopifyOrder) -> list[WebshopVatBreakdownLine]:
  """Per-rate VAT buckets reconstructed from the ORDER-LEVEL taxLines. Shopify reports the tax charged per rate but no per-rate net,
  so the net is derived arithmetically: net = tax / rate. The derivation is exact to within öre rounding (Shopify computes each tax
  from its taxable net) and, unlike summing line items, immune to cart-level discount allocations, line-item pagination truncation
  and the taxesIncluded mode. Whatever the buckets do not cover (zero-rated goods, tips) becomes a 0%-bucket via the remainder
  against the charged total. [] when the tax data is unusable (a charged tax without a reported rate, or buckets exceeding the
  total): the booking dialog then falls back to ratio inference, same as the WooCommerce hardened-store case."""
  return _breakdown_lines(_vat_buckets(order))


@dataclass(frozen=True, slots=True)
class RefundVat:
  breakdown: list[WebshopVatBreakdownLine]
  total_tax: float


def build_refund_vat_breakdown(order: ShopifyOrder, refund: ShopifyRefund) -> RefundVat:
  """VAT buckets for one refund: the PARENT order's breakdown prorated by refund/order ratio, so the VAT reversal follows the sale's
  actual mix and a refund never books without a moms reversal. Shopify's Refund object reports no per-rate tax without paging a
  refundLineItems connection per refund, so proration is the whole strategy here, not just the amount-only fallback it is for
  WooCommerce. Magnitudes are returned positive; row_type 'refund' carries the direction.

  When per-rate bucketing is refused (parent breakdown []), the parent's TOTAL tax is still prorated into total_tax: the refund row
  then carries the moms reversal through the booking dialog's ratio-inference fallback as an editable bucket, instead of silently
  prefilling a 0%-refund whose reversal never reaches 2611."""
  order_buckets = _vat_buckets(order)
  order_total = abs(_total_of(order) or 0.0)
  refund_amount = abs(_parse_amount(refund["totalRefundedSet"]["shopMoney"]["amount"]) or 0.0)
  if order_total == 0 or refund_amount == 0:
    return RefundVat([], 0.0)
  ratio = refund_amount / order_total
  if not order_buckets:
    parent_tax = _part_tax(order["taxLines"] or [])
    return RefundVat([], round_ore_double(parent_tax * ratio) if parent_tax > 0 else 0.0)
  # Per-bucket rounding drift lands on the booking's 3740 residual line.
  prorated = [_Bucket(b.rate, round_ore_double(b.net * ratio), round_ore_double(b.tax * ratio)) for b in order_buckets]
  prorated = [b for b in prorated if b.net != 0 or b.tax != 0]
  total_tax = 0.0
  for bucket in prorated:
    total_tax += bucket.tax
  return RefundVat(_breakdown_lines(prorated), round_ore_double(total_tax))


def _part_tax(tax_lines: Sequence[ShopifyTaxLine]) -> float:
  """Sum of one part's tax lines."""
  total = 0.0
  for line in tax_lines:
    total += _parse_amount(line["priceSet"]["shopMoney"]["amount"]) or 0.0
  return round_ore_double(total)


def _part_rate(tax_lines: Sequence[ShopifyTaxLine]) -> float | None:
  """The part's single VAT rate, 0 when untaxed, None when mixed/unreported."""
  rates: set[float] = set()
  for line in tax_lines:
    if (_parse_amount(line["priceSet"]["shopMoney"]["amount"]) or 0.0) == 0:
      continue
    rate = _rate_of(line)
    if rate is None:
      return None
    rates.add(rate)
  if not rates:
    return 0.0
  return next(iter(rates)) if len(rates) == 1 else None


def map_line_items(order: ShopifyOrder) -> list[WebshopOrderLineItem]:
  """The stored line snapshot covers EVERYTHING inside the order's total (product lines + shipping) or nothing. The invoice
  conversion builds its rows from this snapshot, so a diverging one would silently bill the customer the wrong amount. Two things
  make Shopify's parts diverge: truncated line-item pages, and cart-level discounts (discountedTotalSet only subtracts line-level
  discounts). Both are caught by the öre-exact sum check below; a dropped snapshot falls back to one aggregate order line at
  conversion time, which is always total-correct. Line totals are stored NET (the invoice conversion applies vat_rate on top),
  decomposed per the shop's taxesIncluded mode."""
  if order["lineItems"]["pageInfo"]["hasNextPage"] or order["shippingLines"]["pageInfo"]["hasNextPage"]:
    return []

  items: list[WebshopOrderLineItem] = []
  covered = 0.0

  def push(name: str, quantity: float, base: float, tax: float, tax_lines: Sequence[ShopifyTaxLine]) -> None:
    nonlocal covered
    net = round_ore_double(base - tax) if order["taxesIncluded"] else base
    covered = covered + net + tax
    rate = _part_rate(tax_lines)
    items.append(
      {
        "name": name,
        "quantity": from_double(to_double(quantity)),
        "total": from_double(net),
        "total_tax": from_double(tax),
        "vat_rate": None if rate is None else from_double(rate),
      }
    )

  for item in order["lineItems"]["nodes"]:
    base = _parse_amount(item["discountedTotalSet"]["shopMoney"]["amount"])
    if base is None:
      return []
    push(item["name"], item["quantity"], base, _part_tax(item["taxLines"]), item["taxLines"])
  for line in order["shippingLines"]["nodes"]:
    base = _parse_amount(line["discountedPriceSet"]["shopMoney"]["amount"])
    if base is None:
      return []
    tax = _part_tax(line["taxLines"])
    if base == 0 and tax == 0:
      continue
    push(line["title"] or "Frakt", 1, base, tax, line["taxLines"])

  if abs(round_ore_double(covered) - (_total_of(order) or 0.0)) > 0.005:
    return []
  return items


def _refunded_total(order: ShopifyOrder) -> float:
  """Sum of refund totals (positive) reported inline on the order."""
  total = 0.0
  for refund in order["refunds"] or []:
    amount = _parse_amount(refund["totalRefundedSet"]["shopMoney"]["amount"])
    if amount is not None:
      total = round_ore_double(total + abs(amount))
  return total


def _iso_country_of(address: ShopifyAddress | None) -> str | None:
  """ISO 3166-1 alpha-2 code of an address; Shopify's ZZ ("unknown region") and junk are none."""
  code = js_trim((address or {}).get("countryCodeV2") or "").upper()
  return code if code != "ZZ" and _COUNTRY.fullmatch(code) else None


def shipping_country_of(order: Mapping[str, Any]) -> str | None:
  """The order's destination country from its shipping address: where the goods go decides how the sale is taxed (domestic, EU
  distance sale under OSS, export). None when the order ships nowhere (digital goods, local pickup) or the store withholds the
  address."""
  return _iso_country_of(order.get("shippingAddress"))


def _ships_nothing(order: ShopifyOrder) -> bool:
  """Whether nothing on the order is physical: the line-item page is complete and every line is a variant that needs no shipping
  (digital products, services). A truncated page or a line without the flag counts as shipping. Stored as
  webshop_orders.ships_nothing on the order and its refunds."""
  nodes = order["lineItems"]["nodes"]
  return not order["lineItems"]["pageInfo"]["hasNextPage"] and len(nodes) > 0 and all(line.get("requiresShipping") is False for line in nodes)


def order_country_of(order: ShopifyOrder) -> str | None:
  """The country stored as webshop_orders.customer_country: the country that decides how the sale is taxed. A goods order takes its
  shipping (destination) country (crm#1032). An order with nothing to ship (#98) has no destination: for electronically supplied
  services to a consumer the place of supply is where the customer lives, and the billing address is one of the listed items of
  evidence for that (art. 24f(a), Implementing Regulation (EU) 282/2011), so it takes the billing country. Never billing for an
  order with a physical line: billing is not where goods go, and a local pickup (goods, no shipping address) stays None rather than
  guessed."""
  return shipping_country_of(order) or (_iso_country_of(order.get("billingAddress")) if _ships_nothing(order) else None)


def order_status(order: ShopifyOrder) -> str:
  """Row status: 'cancelled' when the store cancelled the order (cancelledAt), else the financial status lowercased (paid,
  partially_refunded, ...). The Orders page reads the cancelled status the same way for every platform."""
  if order["cancelledAt"]:
    return WEBSHOP_ORDER_CANCELLED_STATUS
  status = order["displayFinancialStatus"]
  return ("paid" if status is None else status).lower()


def _shared_columns(connection: Mapping[str, Any], shop_scope: str, order: ShopifyOrder) -> dict[str, Any]:
  """What an order row and its refund rows have in common. No customer identity is read (names, emails, street addresses; all
  protected customer data in Shopify), so the Orders page shows no customer and "Skapa faktura" starts without a prefilled one.
  The one address fact read is the country (order_country_of); a refund reverses its order's sale, so it takes the order's country
  and goods-or-services reading (the Refund object carries no address of its own)."""
  gateways = order["paymentGatewayNames"]
  return {
    "platform": "shopify",
    "store_scope": shop_scope,
    "store_label": connection["shop_name"],
    "connection_id": connection["id"],
    "order_number": order["name"],
    "is_paid": True,
    "customer_name": None,
    "customer_company": None,
    "customer_email": None,
    "customer_orgnr": None,
    "customer_country": order_country_of(order),
    "ships_nothing": _ships_nothing(order),
    "payment_method": gateways[0] if gateways else None,
    "payment_method_title": ", ".join(gateways) or None,
    "gateway_reference": None,
  }


def map_order_to_webshop_row(connection: Mapping[str, Any], shop_scope: str, order: ShopifyOrder) -> list[WebshopOrderUpsert]:
  """One paid order as its webshop_orders upsert row. Zero-total orders (100% discount) carry no bookable money event; importing
  them would strand an unbookable "Att bokföra" row (the engine refuses zero-sum entries)."""
  if not order_qualifies(order):
    return []
  total = _total_of(order)
  if total is None or total == 0:
    return []
  return [
    WebshopOrderUpsert(
      **_shared_columns(connection, shop_scope, order),
      row_type="order",
      parent_external_id=None,
      external_id=shopify_order_external_id(shop_scope, order["legacyResourceId"]),
      platform_order_id=order["legacyResourceId"],
      status=order_status(order),
      order_date=_iso_date_of(order["createdAt"]),
      paid_date=_iso_date_of(order["processedAt"]),
      currency=order["totalPriceSet"]["shopMoney"]["currencyCode"].upper(),
      total=from_double(total),
      total_tax=from_double(_part_tax(order["taxLines"])),
      vat_breakdown=build_vat_breakdown(order),
      line_items=map_line_items(order),
      refunded_total=from_double(_refunded_total(order)),
    )
  ]


def map_refund_to_webshop_row(connection: Mapping[str, Any], shop_scope: str, order: ShopifyOrder, refund: ShopifyRefund) -> list[WebshopOrderUpsert]:
  """One refund of a paid order as its negative upsert row."""
  amount = _parse_amount(refund["totalRefundedSet"]["shopMoney"]["amount"])
  if amount is None or amount == 0:
    return []
  vat = build_refund_vat_breakdown(order, refund)
  refund_date = _iso_date_of(refund["createdAt"])
  return [
    WebshopOrderUpsert(
      **_shared_columns(connection, shop_scope, order),
      row_type="refund",
      parent_external_id=shopify_order_external_id(shop_scope, order["legacyResourceId"]),
      external_id=shopify_refund_external_id(shop_scope, refund["legacyResourceId"]),
      platform_order_id=refund["legacyResourceId"],
      status="refund",
      order_date=refund_date,
      paid_date=refund_date,
      currency=refund["totalRefundedSet"]["shopMoney"]["currencyCode"].upper(),
      total=from_double(-abs(amount)),
      total_tax=from_double(0.0 - vat.total_tax),
      vat_breakdown=vat.breakdown,
      line_items=[],
      refunded_total=from_double(0.0),
    )
  ]


def _build_page_rows(
  connection: Mapping[str, Any], shop_scope: str, orders: Sequence[ShopifyOrder], summary: ShopifySyncSummary, log: Logger
) -> list[WebshopOrderUpsert]:
  """Upsert rows for one page of orders: order rows plus inline refund rows."""
  rows: list[WebshopOrderUpsert] = []
  for order in orders:
    # Refunds only exist in the feed for qualifying (paid) orders: a refund row without its parent would be an unexplainable
    # negative.
    if not order_qualifies(order):
      continue
    # A corrupt total is counted and logged, never silently identical to a zero-total order. Deliberately NOT held via the cursor:
    # a permanently corrupt total would stall the whole feed forever, where a skipped row plus a loud error can be followed up.
    if order_amount_unparseable(order):
      summary.errors += 1
      log.warning("unparseable order total; row skipped", orderId=order["legacyResourceId"], total=order["totalPriceSet"]["shopMoney"]["amount"])
    rows.extend(map_order_to_webshop_row(connection, shop_scope, order))
    for refund in order["refunds"]:
      summary.refunds_fetched += 1
      amount = refund["totalRefundedSet"]["shopMoney"]["amount"]
      if _parse_amount(amount) is None:
        summary.errors += 1
        log.warning("unparseable refund amount; row skipped", orderId=order["legacyResourceId"], refundId=refund["legacyResourceId"], amount=amount)
      rows.extend(map_refund_to_webshop_row(connection, shop_scope, order, refund))
  return rows


def _now_ms() -> float:
  return float(math.floor(time.time() * 1000))


def _js_min(a: float, b: float) -> float:
  """`Math.min`: NaN when either is, so a floor from an unreadable updatedAt holds the cursor where it stood."""
  return math.nan if math.isnan(a) or math.isnan(b) else min(a, b)


def _iso(ms: float) -> str:
  return (_EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _updated_at_ms(order: ShopifyOrder) -> float:
  ms = js_date_parse(order["updatedAt"])
  return math.nan if ms is None else ms


def resolve_window_start_iso(connection: Mapping[str, Any]) -> str:
  """Window start (ISO, UTC) for the updated_at filter. The cursor is the start date: cursor minus the 24h overlap, clamped so the
  overlap never reaches behind the point this connection is responsible for (the connection moment, or an explicit backfill cursor
  when that is earlier). A null cursor falls back to the connection's own start, never to a fixed number of days (see
  api.transactions.feed_sync)."""
  window = CursorWindowConnection(cursor=connection["last_order_synced_at"], connected_at=connection["connected_at"], created_at=connection["created_at"])
  return _iso(resolve_window_start_ms(window, _CURSOR_OVERLAP_MS))


async def sync_shopify_orders(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None
) -> ShopifySyncSummary:
  """One run over the connection's window. `deadline_ms` is the absolute deadline (epoch ms) of the caller's time budget, enforced
  between pages: the cursor advances only over fully-processed pages, so the next run resumes exactly where this one stopped."""
  log = log or _default_log
  summary = ShopifySyncSummary()
  if connection["status"] != "active" or not connection["client_id_encrypted"] or not connection["client_secret_encrypted"]:
    return summary

  repository = ShopifyRepository(session, connection["company_id"])
  shop_scope = shopify_shop_scope(connection["shop_domain"])
  run_start_ms = _now_ms()
  updated_at_min = resolve_window_start_iso(connection)
  after: str | None = None
  cursor = connection["last_order_synced_at"]
  prev_cursor_ms = (js_date_parse(cursor) or 0.0) if cursor else 0.0
  # Earliest incomplete work this run; the persisted cursor never passes it.
  failure_floor_ms = math.inf
  # True once the whole window was listed to its end (empty page or last page).
  window_exhausted = False
  # Once the store withholds addresses it does so for every order (an app-level grant), so the rest of the run stops asking.
  include_addresses = True

  async def advance_cursor(target_ms: float) -> None:
    """Monotonic (never regresses below the pre-run cursor) and capped by the failure floor. error_message is cleared on progress so
    a resolved incident stops showing in the panel."""
    nonlocal prev_cursor_ms
    candidate_ms = _js_min(target_ms, failure_floor_ms)
    if candidate_ms > prev_cursor_ms:
      await repository.update_connection(connection["id"], last_order_synced_at=_EPOCH + timedelta(milliseconds=candidate_ms), error_message=None)
      connection["last_order_synced_at"] = _iso(candidate_ms)
      prev_cursor_ms = candidate_ms
    await session.commit()

  try:
    # Token exchange happens up front (the token lives ~24h, far longer than any run); a dead client secret surfaces here as a
    # revoked-classified error before any paging starts.
    store = await api_client.create_shopify_session(credentials_of(connection))

    while True:
      if deadline_ms is not None and _now_ms() >= deadline_ms:
        summary.deadline_reached = True
        processed = summary.inserted + summary.updated + summary.unchanged
        log.info("time budget exhausted; stopping order sync", connectionId=connection["id"], processed=processed)
        break

      page = await api_client.list_orders_page(store, updated_at_min=updated_at_min, after=after, include_addresses=include_addresses)
      if page.addresses_withheld:
        # Not an error: amounts and VAT do not depend on it, and the rows simply carry no country. The panel tells the merchant
        # which Shopify permission to grant.
        summary.shipping_country_withheld = True
        include_addresses = False
        log.warning("store withholds addresses; order country left empty", connectionId=connection["id"])
      if not page.orders:
        window_exhausted = True
        break
      summary.fetched += len(page.orders)

      rows = _build_page_rows(connection, shop_scope, page.orders, summary, log)
      if rows:
        result = await ingest.upsert_webshop_orders(session, connection["company_id"], connection["user_id"], rows)
        summary.inserted += result.inserted
        summary.updated += result.updated
        summary.unchanged += result.unchanged
        summary.frozen_flagged += result.frozen_flagged
        summary.cross_marked += result.cross_marked
        summary.errors += result.errors
        if result.errors > 0:
          # Failed upserts are dropped inside the service; hold the cursor below this page so the next run re-lists and retries it
          # rather than turning a transient DB error into permanently missing rows.
          failure_floor_ms = _js_min(failure_floor_ms, _updated_at_ms(page.orders[0]) - 1000)

      await advance_cursor(_updated_at_ms(page.orders[-1]))

      if not page.has_next_page:
        window_exhausted = True
        break
      after = page.end_cursor

      if summary.fetched >= _MAX_ORDERS_PER_RUN:
        log.warning("order cap reached; remaining orders resume next run", connectionId=connection["id"], cap=_MAX_ORDERS_PER_RUN)
        break

    # Watermark advance: a fully-listed window means "scanned through run start", even when it produced no rows. Without this, an
    # empty first run keeps a NULL cursor forever, and the cron's oldest-first selection (nulls first) lets quiet stores permanently
    # take the front of every night's run. The 24h overlap re-poll still covers updates that landed while the run was in flight.
    if window_exhausted:
      await advance_cursor(run_start_ms)
  except Exception as error:
    if not api_client.is_revoked_credentials_error(error):
      raise
    # The app was deleted or its secret rotated in the Dev Dashboard: flip the connection so the UI offers a reconnect instead of
    # the cron retrying forever.
    summary.revoked = True
    await repository.revoke_connection(connection["id"], "Butiken avvisade appens uppgifter. Anslut butiken igen.")
    log.warning("credentials revoked upstream; connection flipped to revoked", connectionId=connection["id"])
    return summary

  log.info("shopify order sync done", connectionId=connection["id"], **summary.to_wire())
  return summary
