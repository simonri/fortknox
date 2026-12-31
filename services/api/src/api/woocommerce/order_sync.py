"""The WooCommerce order sync: the store's orders and refunds as rich rows in webshop_orders (the Orders page), port of
src/extensions/general/woocommerce/lib/order-sync.ts.

Every order imports except trash and failed (including unpaid ones: the Orders page shows order state and the invoice flow needs
pre-payment orders), carrying the full booking underlag the wc/v3 payload already contains: customer billing snapshot, payment
method, per-rate VAT breakdown and line items. Refunds are separate negative rows parented to their order. Nothing here books
anything (feed-only doctrine). The write path is api.webshop_orders.ingest, which owns FX enrichment, the frozen-row rules for
booked orders and the cross-mark against rows the retired transactions feed already imported.

Pagination is cursor-based, not offset-based: each list call asks for modified_after=<cursor>, page 1, and the cursor moves to the
page's last date_modified. A mid-run modification simply re-surfaces the order later in the same run. The one case that still needs
offsets is a run of more than WC_PAGE_SIZE orders sharing one date_modified second (bulk edits, migrations): those are paged
through with an increasing page number at a FIXED cursor, because modified_after is strictly exclusive and advancing it would skip
the rest of the tie. Ties that span a page boundary after the cursor moved are picked up by the next run's overlap re-poll.

Cursor: woocommerce_connections.last_order_synced_at, re-polled with a 24h overlap; that is how status changes, late date_paid and
new refunds land. It never advances past failed work: a page with refund-fetch failures, upsert errors or deadline-skipped refunds
caps the persisted cursor just below the earliest affected order's date_modified, so the next run re-lists exactly the orders whose
rows are incomplete. A window listed to its end moves the cursor to the run start (the scanned-through watermark), so a quiet store
does not re-list the same window every night. Activation seeds the cursor with the connection moment, so the first run starts
there; older history is an explicit choice (POST /backfill moves the cursor back).

Rows behind company_settings.bookkeeping_locked_through import too (the page is an order overview, not just a booking queue); the
booking route and the period-lock triggers refuse to BOOK them.

Each statement committed on its own in the TS; here the run commits after each page, so an interrupted run keeps what it
processed."""

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.common.dates import today_iso_stockholm
from api.common.js_error import error_message, is_number, js_str
from api.common.js_number import js_parse_float
from api.common.js_regex import js_re
from api.common.shared_types import WebshopOrderLineItem, WebshopVatBreakdownLine
from api.common.zod import js_trim
from api.logging import Logger
from api.money import from_double, round_ore_double, to_double
from api.transactions.feed_sync import CursorWindowConnection, resolve_window_start_ms
from api.webshop_orders import ingest
from api.webshop_orders.order_cron import OrderSyncSummary
from api.webshop_orders.types import WebshopOrderUpsert
from api.woocommerce import api_client, skipped_orders
from api.woocommerce.connect import credentials_of
from api.woocommerce.order_currency import resolve_order_currency
from api.woocommerce.repository import WooCommerceRepository
from api.woocommerce.skipped_orders import SkippedOrdersChange, SkippedSighting
from api.woocommerce.types import WooOrder, WooRefund

_default_log: Logger = structlog.get_logger("woocommerce/order-sync")

WOOCOMMERCE_IMPORT_SOURCE = "woocommerce"
"""transactions.import_source the retired feed used; kept for reference."""
_CURSOR_OVERLAP_MS = 24 * 60 * 60 * 1000
"""Cursor re-poll overlap; upsert-on-external_id makes overlaps idempotent."""
_MAX_ORDERS_PER_RUN = 10_000
"""Safety cap on orders per run (matches the Stripe feed's). The real bound is the caller's deadline; hitting this cap is logged
loudly because a silent cap reads as "covered everything" when it did not. The cursor resumes where a truncated run stopped."""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ORGNR = js_re(r"(\d{6})[-\s]?(\d{4})")
_ORGNR_KEY = js_re(r"org(anisations)?[._\s-]*n(umme)?r", "i")


# STORED-KEY FORMATS. These are persisted to webshop_orders.external_id (and historically to transactions.external_id by the
# retired feed; the cross-mark join depends on the schemes staying byte-identical). Changing a template silently orphans every
# prior row and re-imports the whole feed on the next sync: any change MUST ship a coordinated backfill.
#
# The scope is the store's normalized host(+path), NOT the connection id, so a disconnect/reconnect of the same store keeps every
# previously imported row deduped.
def woo_store_scope(store_url: str) -> str:
  return store_url.removeprefix("https://")


def woo_order_external_id(store_scope: str, order_id: int) -> str:
  return f"woo_{store_scope}_order_{order_id}"


def woo_refund_external_id(store_scope: str, refund_id: int) -> str:
  return f"woo_{store_scope}_refund_{refund_id}"


@dataclass(slots=True)
class WooCommerceSyncSummary(OrderSyncSummary):
  fetched: int = 0
  """Orders listed from the store (all statuses in the window)."""
  refunds_fetched: int = 0
  """Refund objects fetched for refunded orders in the window."""
  unchanged: int = 0
  removed: int = 0
  """Rows deleted because the store now reports the order as failed."""
  frozen_flagged: int = 0
  """Booked rows whose financials drifted remotely (flagged, not touched)."""
  cross_marked: int = 0
  """Rows linked to a row the retired transactions feed already imported."""
  unknown_currency: int = 0
  """Orders skipped because their currency is not an ISO code and not the store currency's own symbol (resolve_order_currency).
  Kept apart from `errors`: syncing again does not help, the store's data has to change."""

  def to_wire(self) -> dict[str, Any]:
    """The summary as the manual routes answer it: the flags only when they are set."""
    return {
      "fetched": self.fetched,
      "refundsFetched": self.refunds_fetched,
      "inserted": self.inserted,
      "updated": self.updated,
      "unchanged": self.unchanged,
      "removed": self.removed,
      "frozenFlagged": self.frozen_flagged,
      "crossMarked": self.cross_marked,
      "unknownCurrency": self.unknown_currency,
      "errors": self.errors,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
    }


def _parse_amount(value: Any) -> float | None:
  """Money fields arrive as strings; unparseable input is None so callers can tell a corrupt total (counted + logged) from a
  legitimate zero."""
  parsed = js_parse_float(js_str(value))
  return round_ore_double(parsed) if math.isfinite(parsed) else None


def order_amount_unparseable(order: WooOrder) -> bool:
  """Whether an order's total cannot be read as money."""
  return _parse_amount(order.get("total")) is None


def _gmt_to_ms(timestamp: str) -> float:
  """wc/v3 _gmt timestamps lack a zone suffix; they are read as UTC."""
  ms = js_date_parse(timestamp if timestamp.endswith("Z") else f"{timestamp}Z")
  return math.nan if ms is None else ms


def _iso_date_of_gmt(timestamp: str) -> str:
  """The Swedish calendar day of a wc/v3 _gmt timestamp ("2026-10-31T23:30:00", UTC with no zone suffix). The order date becomes the
  verifikat date, its VAT period and its FX date: a sale at 00:30 on 1 November in Stockholm belongs to November, not to the UTC day
  before it (#58). An unparseable value keeps its own date part."""
  ms = _gmt_to_ms(timestamp)
  return today_iso_stockholm(_EPOCH + timedelta(milliseconds=ms)) if math.isfinite(ms) else timestamp.split("T")[0]


def order_is_paid(order: WooOrder) -> bool:
  """Whether the order has been paid (drives is_paid and refund fetching)."""
  return bool(order.get("date_paid_gmt"))


def order_imports(order: WooOrder) -> bool:
  """Which orders exist in the feed. Trash is the store's recycle bin; failed is a checkout whose payment never went through, so it
  carries no money event (failed attempts flooded the Orders page as permanently unbookable "Ej betald" rows)."""
  return order["status"] not in ("trash", "failed")


def order_removes(order: WooOrder) -> bool:
  """Orders whose already-imported rows should be REMOVED on re-poll: a pending order that transitions to failed would otherwise sit
  stale forever. A failed order that has a date_paid is NOT removed: money moved at some point (gateway void, admin bulk-edit
  mistake), and deleting the row would hide a possibly real money event, the same reason trash keeps its skip-only semantics."""
  return order["status"] == "failed" and not order_is_paid(order)


def extract_orgnr(order: WooOrder) -> str | None:
  """Best-effort Swedish orgnr from the billing company field or B2B-plugin meta. NEVER trusted for legal invoice fields without user
  confirmation: plugins vary and customers typo."""
  from_company = _ORGNR.search((order.get("billing") or {}).get("company") or "")
  if from_company:
    return f"{from_company[1]}-{from_company[2]}"
  for meta in order.get("meta_data") or []:
    value = meta.get("value")
    if not isinstance(value, str) or not _ORGNR_KEY.search(js_str(meta.get("key"))):
      continue
    match = _ORGNR.search(value)
    if match:
      return f"{match[1]}-{match[2]}"
  return None


# ── VAT ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

type _Part = Mapping[str, Any]
"""A money-bearing part of an order or refund: product line, shipping or fee."""


@dataclass(slots=True)
class _Bucket:
  rate: float
  net: float = 0.0
  tax: float = 0.0


class _Buckets:
  """Per-rate buckets, in the order the rates were first seen."""

  def __init__(self) -> None:
    self._by_rate: dict[float, _Bucket] = {}

  def add(self, rate: float, net: float, tax: float) -> None:
    bucket = self._by_rate.setdefault(rate, _Bucket(rate))
    bucket.net = round_ore_double(bucket.net + net)
    bucket.tax = round_ore_double(bucket.tax + tax)

  def by_rate(self) -> list[_Bucket]:
    """Highest rate first."""
    return sorted(self._by_rate.values(), key=lambda b: -b.rate)


def _breakdown_lines(buckets: Sequence[_Bucket]) -> list[WebshopVatBreakdownLine]:
  return [{"rate": from_double(b.rate), "net": from_double(b.net), "tax": from_double(b.tax)} for b in buckets]


def _total_tax_of(buckets: Sequence[_Bucket]) -> float:
  total = 0.0
  for bucket in buckets:
    total += bucket.tax
  return round_ore_double(total)


def _rate_map_of(order: WooOrder) -> dict[Any, float]:
  return {line["rate_id"]: to_double(line["rate_percent"]) for line in order.get("tax_lines") or [] if is_number(line.get("rate_percent"))}


def _net_of(part: _Part) -> float:
  return _parse_amount(part.get("total")) or 0.0


def _tax_of(part: _Part) -> float:
  return _parse_amount(part.get("total_tax")) or 0.0


def _joined_rate(part: _Part, rate_by_tax_id: Mapping[Any, float]) -> float | None:
  """The rate of the part's first readable tax, through the order's tax_lines."""
  for tax in part.get("taxes") or []:
    if _parse_amount(tax.get("total")) is not None:
      return rate_by_tax_id.get(tax.get("id"))
  return None


def _rate_of_part(part: _Part, rate_by_tax_id: Mapping[Any, float]) -> float:
  """Resolve one part's VAT rate: tax_lines join first, own ratio second."""
  joined = _joined_rate(part, rate_by_tax_id)
  if joined is not None:
    return joined
  net, tax = _net_of(part), _tax_of(part)
  if tax == 0 or net == 0:
    return 0.0
  # Signed ratio: a negative discount line at 25% has tax/net > 0 too.
  return next((rate for rate in (25.0, 12.0, 6.0) if abs(tax / net - rate / 100) < 0.01), 25.0)


def _vat_buckets(order: WooOrder) -> list[_Bucket]:
  rate_by_tax_id = _rate_map_of(order)
  parts: list[_Part] = [*(order.get("line_items") or []), *(order.get("shipping_lines") or []), *(order.get("fee_lines") or [])]
  # "Tax data" means an actual per-line tax allocation. wc/v3 serializes `taxes: []` on every line even when the store hides tax
  # detail, so an empty array proves nothing; a non-empty taxes array or a non-zero total_tax does.
  saw_tax_data = False
  buckets = _Buckets()
  for part in parts:
    net, tax = _net_of(part), _tax_of(part)
    if part.get("taxes") or tax != 0:
      saw_tax_data = True
    buckets.add(_rate_of_part(part, rate_by_tax_id), net, tax)
  if not saw_tax_data and (_parse_amount(order.get("total_tax")) or 0.0) > 0:
    return []
  return [b for b in buckets.by_rate() if b.net != 0 or b.tax != 0]


def build_vat_breakdown(order: WooOrder) -> list[WebshopVatBreakdownLine]:
  """Group the order's line, shipping and fee taxes into per-rate buckets. Buckets carry SIGNED amounts: a discount/gift-card line
  contributes a negative net so the booking split books it as a revenue reduction, not flipped revenue. When the payload carries no
  usable tax data at all but the order total says tax was charged (hardened stores stripping tax detail), it is [] and the booking
  dialog falls back to ratio inference."""
  return _breakdown_lines(_vat_buckets(order))


@dataclass(frozen=True, slots=True)
class RefundVat:
  breakdown: list[WebshopVatBreakdownLine]
  total_tax: float


def build_refund_vat_breakdown(order: WooOrder, refund: WooRefund) -> RefundVat:
  """VAT buckets for one refund. Preference order:

  1. The refund's own line allocation (line_items with negative totals), grouped like the order's parts; magnitudes are positive (the
     refund row's row_type carries the direction).
  2. Amount-only refunds: the PARENT order's breakdown prorated by refund/order ratio, so the VAT reversal follows the sale's actual
     mix. Never a confident 0%-bucket for a sale that carried VAT: that would book a refund with no moms reversal."""
  parts: list[_Part] = [part for part in refund.get("line_items") or [] if _net_of(part) != 0 or _tax_of(part) != 0]
  if parts:
    rate_by_tax_id = _rate_map_of(order)
    buckets = _Buckets()
    for part in parts:
      buckets.add(_rate_of_part(part, rate_by_tax_id), abs(_net_of(part)), abs(_tax_of(part)))
    own = buckets.by_rate()
    return RefundVat(_breakdown_lines(own), _total_tax_of(own))

  # Per-bucket rounding drift lands on the booking's 3740 residual line.
  order_buckets = _vat_buckets(order)
  order_total = abs(_parse_amount(order.get("total")) or 0.0)
  refund_amount = abs(_parse_amount(refund.get("amount")) or 0.0)
  if not order_buckets or order_total == 0 or refund_amount == 0:
    return RefundVat([], 0.0)
  ratio = refund_amount / order_total
  prorated = [_Bucket(b.rate, round_ore_double(b.net * ratio), round_ore_double(b.tax * ratio)) for b in order_buckets]
  prorated = [b for b in prorated if b.net != 0 or b.tax != 0]
  return RefundVat(_breakdown_lines(prorated), _total_tax_of(prorated))


# ── Rows ─────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _map_line_items(order: WooOrder) -> list[WebshopOrderLineItem]:
  """The stored line snapshot covers EVERYTHING inside order.total: product lines, shipping and fees. The invoice conversion builds
  its rows from this snapshot, so an omitted shipping line would silently shrink the customer's invoice."""
  rate_by_tax_id = _rate_map_of(order)

  def snapshot(part: _Part, name: Any, quantity: Any) -> WebshopOrderLineItem:
    rate = _joined_rate(part, rate_by_tax_id)
    return {
      "name": name,
      "quantity": from_double(to_double(quantity)) if is_number(quantity) else quantity,
      "total": from_double(_net_of(part)),
      "total_tax": from_double(_tax_of(part)),
      "vat_rate": None if rate is None else from_double(rate),
    }

  return [
    *(snapshot(item, item.get("name"), item.get("quantity")) for item in order.get("line_items") or []),
    *(snapshot(line, line.get("method_title") or "Frakt", 1) for line in order.get("shipping_lines") or [] if _net_of(line) != 0),
    *(snapshot(line, line.get("name") or "Avgift", 1) for line in order.get("fee_lines") or [] if _net_of(line) != 0),
  ]


def _billing_text(value: Any) -> str | None:
  """One billing address field, trimmed; blank, or not text at all (plugins can reshape the payload), is None."""
  return js_trim(value) or None if isinstance(value, str) else None


def _refunded_total(order: WooOrder) -> float:
  """Sum of refund totals (positive) reported inline on the order."""
  total = 0.0
  for refund in order.get("refunds") or []:
    amount = _parse_amount(refund.get("total"))
    if amount is not None:
      total = round_ore_double(total + abs(amount))
  return total


def order_currency(connection: Mapping[str, Any], order: WooOrder) -> str | None:
  """The order's ISO currency, or None when it cannot be known (the order is then skipped, with its refunds; see
  order_currency.py)."""
  return resolve_order_currency(order.get("currency"), connection["currency"])


def _shared_columns(connection: Mapping[str, Any], store_scope: str, order: WooOrder, currency: str) -> dict[str, Any]:
  """What an order row and its refund rows have in common."""
  billing = order.get("billing") or {}
  name = js_trim(" ".join(js_str(part) for part in (billing.get("first_name"), billing.get("last_name")) if part))
  return {
    "platform": "woocommerce",
    "store_scope": store_scope,
    "store_label": connection["store_name"],
    "connection_id": connection["id"],
    "order_number": order["number"],
    "currency": currency,
    "customer_name": name or None,
    "customer_company": billing.get("company") or None,
    "customer_email": billing.get("email") or None,
    "customer_orgnr": extract_orgnr(order),
    "customer_country": (billing.get("country") or "").upper() or None,
    "payment_method": order.get("payment_method") or None,
    "payment_method_title": order.get("payment_method_title") or None,
  }


def map_order_to_webshop_row(connection: Mapping[str, Any], store_scope: str, order: WooOrder) -> list[WebshopOrderUpsert]:
  """One order as its webshop_orders upsert row. Zero-total orders (100% coupon) carry no bookable money event; importing them would
  strand an unbookable "Att bokföra" row (the engine refuses zero-sum entries and feed rows are undeletable)."""
  if not order_imports(order):
    return []
  total = _parse_amount(order.get("total"))
  if total is None or total == 0:
    return []
  currency = order_currency(connection, order)
  if currency is None:
    return []
  billing = order.get("billing") or {}
  date_paid = order.get("date_paid_gmt")
  return [
    WebshopOrderUpsert(
      **_shared_columns(connection, store_scope, order, currency),
      row_type="order",
      parent_external_id=None,
      external_id=woo_order_external_id(store_scope, order["id"]),
      platform_order_id=str(order["id"]),
      status=order["status"],
      is_paid=order_is_paid(order),
      order_date=_iso_date_of_gmt(order["date_created_gmt"]),
      paid_date=_iso_date_of_gmt(date_paid) if date_paid else None,
      total=from_double(total),
      total_tax=from_double(_parse_amount(order.get("total_tax")) or 0.0),
      vat_breakdown=build_vat_breakdown(order),
      line_items=_map_line_items(order),
      # For the customer Skapa faktura creates from the order. Refund rows never become an invoice and carry none.
      customer_address_line1=_billing_text(billing.get("address_1")),
      customer_address_line2=_billing_text(billing.get("address_2")),
      customer_postal_code=_billing_text(billing.get("postcode")),
      customer_city=_billing_text(billing.get("city")),
      gateway_reference=order.get("transaction_id") or None,
      refunded_total=from_double(_refunded_total(order)),
    )
  ]


def map_refund_to_webshop_row(connection: Mapping[str, Any], store_scope: str, order: WooOrder, refund: WooRefund) -> list[WebshopOrderUpsert]:
  """One refund of a paid order as its negative upsert row. Its VAT reversal comes from its own line allocation, else prorated from the
  parent order's mix: without it the refund books with zero moms and ruta 10 stays over-declared. Buckets hold positive magnitudes;
  row_type 'refund' carries the direction, and total/total_tax are negative like the money movement."""
  amount = _parse_amount(refund.get("amount"))
  if amount is None or amount == 0:
    return []
  currency = order_currency(connection, order)
  if currency is None:
    return []
  vat = build_refund_vat_breakdown(order, refund)
  refund_date = _iso_date_of_gmt(refund["date_created_gmt"])
  return [
    WebshopOrderUpsert(
      **_shared_columns(connection, store_scope, order, currency),
      row_type="refund",
      parent_external_id=woo_order_external_id(store_scope, order["id"]),
      external_id=woo_refund_external_id(store_scope, refund["id"]),
      platform_order_id=str(refund["id"]),
      status="refund",
      is_paid=True,
      order_date=refund_date,
      paid_date=refund_date,
      total=from_double(-abs(amount)),
      total_tax=from_double(0.0 - vat.total_tax),
      vat_breakdown=vat.breakdown,
      line_items=[],
      gateway_reference=None,
      refunded_total=from_double(0.0),
    )
  ]


# ── The run ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def _now_ms() -> float:
  return float(math.floor(time.time() * 1000))


def _iso(ms: float) -> str:
  return (_EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Skipped:
  sighting: SkippedSighting
  modified_ms: float
  """date_modified, so a failed list write can hold the cursor below the order."""


@dataclass(slots=True)
class _PageRows:
  rows: list[WebshopOrderUpsert] = field(default_factory=list)
  removal_external_ids: list[str] = field(default_factory=list)
  """external_ids of orders whose existing rows should be removed (failed)."""
  incomplete_modified_ms: list[float] = field(default_factory=list)
  """date_modified of every order whose refund rows are incomplete this run (fetch failed or skipped on deadline). The cursor must
  not advance past these: the next run has to re-list them."""
  hit_deadline: bool = False
  skipped: list[_Skipped] = field(default_factory=list)
  """Orders skipped for an unresolvable currency, for the durable list (skipped_orders.py)."""
  imported_order_ids: list[int] = field(default_factory=list)
  """Orders whose order row is in `rows`: imported once the upsert succeeds."""
  gone_order_ids: list[int] = field(default_factory=list)
  """Orders the store no longer reports as importing (failed, trash)."""


def _skip(order: WooOrder, connection: Mapping[str, Any], log: Logger) -> _Skipped:
  log.warning("order currency is not an ISO code; order skipped", orderId=order["id"], currency=order.get("currency"), storeCurrency=connection["currency"])
  number, created = order.get("number"), order.get("date_created_gmt")
  return _Skipped(
    sighting={
      "order_id": order["id"],
      "order_number": number if isinstance(number, str) and number else str(order["id"]),
      "order_date": _iso_date_of_gmt(created) if created else None,
      "currency": js_str(order.get("currency")),
    },
    modified_ms=_gmt_to_ms(order["date_modified_gmt"]),
  )


async def _build_page_rows(
  creds: api_client.WooCredentials,
  connection: Mapping[str, Any],
  store_scope: str,
  orders: Sequence[WooOrder],
  summary: WooCommerceSyncSummary,
  log: Logger,
  deadline_ms: float | None,
) -> _PageRows:
  """Upsert rows for one page of orders: order rows plus refund rows."""
  page = _PageRows()
  for order in orders:
    if order_removes(order):
      page.removal_external_ids.append(woo_order_external_id(store_scope, order["id"]))
    # Non-importing orders contribute nothing else; skipping here also keeps their refunds out of the feed. Unreachable for trash in
    # practice (the list call asks for status=any, which excludes trash), and a failed order's refund would parent to a row being
    # removed: an unexplainable negative either way.
    if not order_imports(order):
      page.gone_order_ids.append(order["id"])
      continue
    # A corrupt total is counted and logged, never silently identical to a zero-total order. Deliberately NOT held via the cursor: a
    # permanently corrupt total would stall the whole feed forever, where a skipped row plus a loud error can be followed up.
    if order_amount_unparseable(order):
      summary.errors += 1
      log.warning("unparseable order total; row skipped", orderId=order["id"], total=order.get("total"))
    # Same doctrine for a currency that is no ISO code: skipped with its refunds (a refund row without its parent is an unexplainable
    # negative), counted, logged and recorded in the durable skipped list (the cursor moves on, so the list is what keeps the order
    # visible until it imports). An order that imports nothing anyway (zero or corrupt total) is not counted a second time.
    if order_currency(connection, order) is None:
      if (_parse_amount(order.get("total")) or 0.0) != 0:
        summary.unknown_currency += 1
        page.skipped.append(_skip(order, connection, log))
      continue
    order_rows = map_order_to_webshop_row(connection, store_scope, order)
    page.rows.extend(order_rows)
    if order_rows:
      page.imported_order_ids.append(order["id"])
    # Refunds only exist for paid orders; a refund row without its parent would be an unexplainable negative.
    if not order_is_paid(order) or not order.get("refunds"):
      continue

    # Refund fetches are one request per refunded order against a slow host; without this check a single mass-refund page could blow
    # through the run's time budget and the cursor would never persist.
    if page.hit_deadline or (deadline_ms is not None and _now_ms() >= deadline_ms):
      page.hit_deadline = True
      page.incomplete_modified_ms.append(_gmt_to_ms(order["date_modified_gmt"]))
      continue

    try:
      refunds = await api_client.list_order_refunds(creds, order["id"])
      summary.refunds_fetched += len(refunds)
      for refund in refunds:
        if _parse_amount(refund.get("amount")) is None:
          summary.errors += 1
          log.warning("unparseable refund amount; row skipped", orderId=order["id"], refundId=refund["id"], amount=refund.get("amount"))
        page.rows.extend(map_refund_to_webshop_row(connection, store_scope, order, refund))
    except Exception as error:
      # The order row still imports; the cursor is capped below this order's date_modified so the next run re-lists it and retries the
      # refunds.
      summary.errors += 1
      page.incomplete_modified_ms.append(_gmt_to_ms(order["date_modified_gmt"]))
      log.warning("refund fetch failed; order held for retry next run", orderId=order["id"], message=error_message(error))
  return page


def resolve_window_start_iso(connection: Mapping[str, Any]) -> str:
  """Window start (ISO, UTC) for the first modified_after list call. The cursor is the start date: cursor minus the 24h overlap,
  clamped so the overlap never reaches behind the point this connection is responsible for (the connection moment, or an explicit
  backfill cursor when that is earlier). A null cursor falls back to the connection's own start, never to a fixed number of days (see
  api.transactions.feed_sync)."""
  window = CursorWindowConnection(cursor=connection["last_order_synced_at"], connected_at=connection["connected_at"], created_at=connection["created_at"])
  return _iso(resolve_window_start_ms(window, _CURSOR_OVERLAP_MS))


class _Cursor:
  """The persisted sync cursor of one run: monotonic (never regresses below the pre-run cursor) and capped by the earliest incomplete
  work of the run. error_message is cleared on progress so a resolved incident stops showing in the panel."""

  def __init__(self, session: AsyncSession, repository: WooCommerceRepository, connection: dict[str, Any]) -> None:
    self._session, self._repository, self._connection = session, repository, connection
    stored = connection["last_order_synced_at"]
    self._ms = (js_date_parse(stored) or 0.0) if stored else 0.0
    self._floor_ms = math.inf

  def hold_below(self, ms: float) -> None:
    """Incomplete work dated `ms`: the next run has to list it again. An unreadable date (NaN) holds the cursor for the whole run, as
    Math.min did."""
    held = ms - 1000
    self._floor_ms = math.nan if math.isnan(held) or math.isnan(self._floor_ms) else min(self._floor_ms, held)

  async def advance(self, target_ms: float) -> None:
    candidate_ms = math.nan if math.isnan(self._floor_ms) else min(target_ms, self._floor_ms)
    if candidate_ms > self._ms:
      await self._repository.update_connection(self._connection["id"], last_order_synced_at=_EPOCH + timedelta(milliseconds=candidate_ms), error_message=None)
      self._connection["last_order_synced_at"] = _iso(candidate_ms)
      self._ms = candidate_ms
    await self._session.commit()


async def sync_woocommerce_orders(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None
) -> WooCommerceSyncSummary:
  """One run over the connection's window. `deadline_ms` is the absolute deadline (epoch ms) of the caller's time budget, enforced
  between pages AND between refund fetches inside a page: the cursor advances only over fully-processed work, so the next run resumes
  exactly where this one stopped."""
  log = log or _default_log
  summary = WooCommerceSyncSummary()
  if connection["status"] != "active" or not connection["consumer_key_encrypted"] or not connection["consumer_secret_encrypted"]:
    return summary

  creds = credentials_of(connection)
  store_scope = woo_store_scope(connection["store_url"])
  repository = WooCommerceRepository(session, connection["company_id"])
  run_start_ms = _now_ms()
  modified_after = resolve_window_start_iso(connection)
  # Offset page within a same-timestamp tie only; 1 whenever the cursor moves.
  tie_page = 1
  cursor = _Cursor(session, repository, connection)
  # True once the window was listed to its end (an empty page).
  window_exhausted = False

  try:
    while True:
      if deadline_ms is not None and _now_ms() >= deadline_ms:
        summary.deadline_reached = True
        processed = summary.inserted + summary.updated + summary.unchanged
        log.info("time budget exhausted; stopping order sync", connectionId=connection["id"], processed=processed)
        break

      orders = await api_client.list_orders_page(creds, modified_after=modified_after, page=tie_page)
      # Termination is an EMPTY page, not a short one: hosts and security plugins may cap per_page below our request, and treating a
      # short page as the end would strand the cursor at the first page forever.
      if not orders:
        window_exhausted = True
        break
      summary.fetched += len(orders)

      page = await _build_page_rows(creds, connection, store_scope, orders, summary, log, deadline_ms)
      if page.hit_deadline:
        summary.deadline_reached = True

      first_ms, last_ms = _gmt_to_ms(orders[0]["date_modified_gmt"]), _gmt_to_ms(orders[-1]["date_modified_gmt"])
      # Orders this page imported for sure; stays empty when the upsert dropped rows (the service does not say which), so a listed
      # order leaves the skipped list only once its row is known to be stored.
      imported_order_ids: list[int] = []

      if page.rows:
        result = await ingest.upsert_webshop_orders(session, connection["company_id"], connection["user_id"], page.rows)
        summary.inserted += result.inserted
        summary.updated += result.updated
        summary.unchanged += result.unchanged
        summary.frozen_flagged += result.frozen_flagged
        summary.cross_marked += result.cross_marked
        summary.errors += result.errors
        if result.errors == 0:
          imported_order_ids = page.imported_order_ids
        else:
          # Failed upserts are dropped inside the service; hold the cursor below this page so the next run re-lists and retries it
          # rather than turning a transient DB error into permanently missing rows.
          cursor.hold_below(first_ms)
      if page.removal_external_ids:
        removal = await ingest.remove_webshop_orders(session, connection["company_id"], page.removal_external_ids)
        summary.removed += removal.removed
        summary.errors += removal.errors
        if removal.errors > 0:
          # Same retry contract as failed upserts.
          cursor.hold_below(first_ms)
      for ms in page.incomplete_modified_ms:
        cursor.hold_below(ms)

      # Durable skipped list, written before the cursor can pass this page. Only this page's delta is applied, merged into the freshly
      # read row under compare-and-swap, so a concurrent run of the same store (manual sync, backfill, cron) cannot drop entries the
      # other added. A failed or still-contended write holds the cursor below the page's skipped orders so the next run sees them
      # again and retries the write.
      change = SkippedOrdersChange(sighted=[s.sighting for s in page.skipped], resolved_order_ids=[*imported_order_ids, *page.gone_order_ids])
      list_write = await skipped_orders.apply_skipped_orders_change(repository, connection["user_id"], store_scope, change, _iso(_now_ms()))
      if list_write in ("failed", "contended"):
        summary.errors += 1
        for skipped in page.skipped:
          cursor.hold_below(skipped.modified_ms)
        log.warning("skipped-orders list write failed; cursor held for retry", connectionId=connection["id"], skipped=len(page.skipped), outcome=list_write)

      await cursor.advance(last_ms)

      if summary.deadline_reached:
        break

      # Advance. A full page entirely inside one date_modified second cannot move the cursor (modified_after is strictly exclusive):
      # page through the tie by offset. Otherwise move the cursor to the page's last row; tie rows cut off at the boundary are
      # recovered by the next run's overlap re-poll.
      if len(orders) >= api_client.WC_PAGE_SIZE and last_ms == first_ms:
        tie_page += 1
      else:
        modified_after = _iso(last_ms)
        tie_page = 1

      if summary.fetched >= _MAX_ORDERS_PER_RUN:
        log.warning("order cap reached; remaining orders resume next run", connectionId=connection["id"], cap=_MAX_ORDERS_PER_RUN)
        break

    # Watermark advance, as in the Shopify and Zettle syncs: a window listed to its end means "scanned through run start", even when it
    # held no orders. Without it a quiet store keeps its old cursor, stays at the front of the cron's oldest-cursor-first candidates and
    # re-lists the same window every night. The 24h overlap re-poll still covers orders modified while the run was in flight.
    if window_exhausted:
      await cursor.advance(run_start_ms)
  except Exception as error:
    if not api_client.is_revoked_credentials_error(error):
      raise
    # The key was deleted or demoted in wp-admin: flip the connection so the UI offers a reconnect instead of the cron retrying
    # forever.
    summary.revoked = True
    await repository.revoke_connection(connection["id"], "Butiken avvisade API-nyckeln. Anslut butiken igen.")
    log.warning("credentials revoked upstream; connection flipped to revoked", connectionId=connection["id"])
    return summary

  log.info("woocommerce order sync done", connectionId=connection["id"], **summary.to_wire())
  return summary
