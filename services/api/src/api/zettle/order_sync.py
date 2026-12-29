"""The Zettle purchase sync: paid POS and online purchases and refunds as rich rows in webshop_orders (the Orders page), port of
src/extensions/general/zettle/lib/order-sync.ts. Feed-only doctrine: nothing here books anything.

Qualification: positive-amount non-refund purchases with at least one non-invoice payment (or no payments, treated as a settled POS
sale). Purchases whose only payment type is IZETTLE_INVOICE are skipped (unpaid invoice). Refunds land as separate negative rows.

Underlag: per-rate VAT from groupedVatAmounts, line-item snapshot from products (+ serviceCharge). Customer fields stay None (POS
rarely has orgnr/email). Currency amounts are minor units from the API.

Each statement committed on its own in the TS. Here the run commits the sync claim and the rotated refresh token at once (another run
must see the claim, and Zettle has already killed the old token), and then after each page, so an interrupted run keeps what it
processed."""

import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.auth.dates import js_date_parse
from api.bookkeeping.gross_split import net_vat, split_gross_vat
from api.common.dates import today_iso_stockholm
from api.common.js_error import is_number, js_str
from api.common.js_number import js_parse_float
from api.common.shared_types import WebshopOrderLineItem, WebshopVatBreakdownLine
from api.logging import Logger
from api.money import from_double, round_ore_double
from api.transactions.bank_sync_failure import recover_transaction
from api.transactions.feed_sync import CursorWindowConnection, resolve_window_start_ms
from api.webshop_orders import ingest
from api.webshop_orders.order_cron import OrderSyncSummary
from api.webshop_orders.types import WebshopOrderUpsert
from api.zettle import api_client, oauth
from api.zettle.credentials import encrypt_credential, refresh_token_of
from api.zettle.repository import ZettleRepository
from api.zettle.types import ZettlePayment, ZettlePurchase

_default_log: Logger = structlog.get_logger("zettle/order-sync")

_CURSOR_OVERLAP_MS = 24 * 60 * 60 * 1000
_MAX_PURCHASES_PER_RUN = 10_000
_VAT_REMAINDER_TOLERANCE = 0.5
_SYNC_LOCK_MS = 6 * 60 * 1000
"""How long a sync claim lasts; longer than the 300 s a run may take."""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_OFFSET_WITHOUT_COLON = re.compile(r"([+-][0-9]{2})([0-9]{2})\Z")


# STORED-KEY FORMAT. Persisted to webshop_orders.external_id. Changing the template silently orphans every prior row. Locked by the
# order sync tests. The scope is organization_uuid, NOT the connection id.


def zettle_store_scope(organization_uuid: str) -> str:
  return organization_uuid


def zettle_purchase_external_id(store_scope: str, purchase_uuid: str) -> str:
  return f"zettle_{store_scope}_purchase_{purchase_uuid}"


@dataclass(slots=True)
class ZettleSyncSummary(OrderSyncSummary):
  fetched: int = 0
  refunds_fetched: int = 0
  unchanged: int = 0
  frozen_flagged: int = 0
  cross_marked: int = 0
  needs_review: int = 0
  """Sales imported unbookable (is_paid false) because the row model cannot express them yet."""
  skipped_unsupported: int = 0
  """Refunds of such sales, not imported at all."""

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
      "needsReview": self.needs_review,
      "skippedUnsupported": self.skipped_unsupported,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
      **({"locked": True} if self.locked else {}),
    }


def from_minor(amount: float) -> float:
  """Minor units -> major currency units."""
  return round_ore_double(amount / 100)


def _timestamp_ms(timestamp: str) -> float | None:
  """`Date.parse` of a Zettle timestamp, whose offset is +0000 or Z."""
  return js_date_parse(_OFFSET_WITHOUT_COLON.sub(r"\1:\2", timestamp))


def iso_date_of(timestamp: str) -> str:
  """The Swedish calendar day of a Zettle timestamp (+0000 or Z). The purchase date becomes the verifikat date, its VAT period and its
  FX date: a sale at 00:30 on 1 November in Stockholm belongs to November, not to the UTC day before it (#58). An unparseable value
  keeps its own date part."""
  ms = _timestamp_ms(timestamp)
  return timestamp.split("T")[0] if ms is None else today_iso_stockholm(_EPOCH + timedelta(milliseconds=ms))


def _purchase_ms(purchase: ZettlePurchase) -> float | None:
  raw = purchase.get("created") or purchase.get("timestamp")
  return _timestamp_ms(raw) if raw else None


def purchase_timestamp_iso(purchase: ZettlePurchase) -> str | None:
  ms = _purchase_ms(purchase)
  return None if ms is None else _iso(ms)


_INVOICE_ONLY = "IZETTLE_INVOICE"


def purchase_qualifies_as_paid_sale(purchase: ZettlePurchase) -> bool:
  """Paid sale: not a refund, positive gross, and not invoice-only. Without payments it is a settled POS sale (common for cash/card
  payloads that omit details in some historical rows)."""
  if purchase.get("refund") is True:
    return False
  if not (purchase.get("amount") or 0) > 0:
    return False
  payments = purchase.get("payments") or []
  return not payments or not all(p.get("type") == _INVOICE_ONLY for p in payments)


def purchase_qualifies_as_refund(purchase: ZettlePurchase) -> bool:
  return purchase.get("refund") is True and purchase["amount"] != 0


_PAYMENT_TITLES = {
  "IZETTLE_CARD": "Kort",
  "IZETTLE_CARD_ONLINE": "Kort online",
  "IZETTLE_CASH": "Kontant",
  "IZETTLE_INVOICE": "Faktura",
  "SWISH": "Swish",
  "VIPPS": "Vipps",
  "MOBILE_PAY": "MobilePay",
  "PAYPAL": "PayPal",
  "GIFTCARD": "Presentkort",
  "STORE_CREDIT": "Tillgodohavande",
  "KLARNA": "Klarna",
}

type ZettleUnsupportedReason = Literal["split_tender", "voucher_tender", "giftcard_sale", "gratuity"]
"""Purchases the v1 row model books wrong if treated as one paid sale to one payment account with revenue per VAT rate:
- split_tender: several payment types; the whole gross would land on the first type's account (and a card + invoice split would count
  as paid).
- voucher_tender: paid with gift card / store credit; Zettle never settles it, so 1686 would overstate the receivable.
- giftcard_sale: a 0 %-rate voucher row is a liability (2421), not momsfri försäljning on 3004 / ruta 42.
- gratuity: tips are never a momsfri sale; the amount semantics are unverified.
Such sales are imported with is_paid = false (bookable only by hand); their refunds are not imported. Deterministic over guessing."""

_VOUCHER_TENDERS = frozenset({"GIFTCARD", "STORE_CREDIT"})


def unsupported_reason(purchase: ZettlePurchase) -> ZettleUnsupportedReason | None:
  payments = purchase.get("payments") or []
  if len({p["type"] for p in payments if p.get("type")}) > 1:
    return "split_tender"
  if any(p.get("type") in _VOUCHER_TENDERS for p in payments):
    return "voucher_tender"
  if any(p.get("type") == "GIFTCARD" for p in purchase.get("products") or []):
    return "giftcard_sale"
  if any(is_number(gratuity := p.get("gratuityAmount")) and gratuity != 0 for p in payments):
    return "gratuity"
  return None


_NEEDS_REVIEW_TITLES: dict[ZettleUnsupportedReason, str] = {
  "split_tender": "Delad betalning: bokför manuellt",
  "voucher_tender": "Betalt med presentkort/tillgodohavande: bokför manuellt",
  "giftcard_sale": "Presentkortsförsäljning: bokför manuellt",
  "gratuity": "Dricks ingår: bokför manuellt",
}


def payment_method_of(payments: Sequence[ZettlePayment] | None) -> tuple[str | None, str | None]:
  """(method, title)"""
  types = [p["type"] for p in payments or [] if p.get("type")]
  if not types:
    return None, None
  return types[0], ", ".join(_PAYMENT_TITLES.get(t, t) for t in types)


def _quantity_of(value: Any) -> float | None:
  """`Number.parseFloat(quantity)`, None when it is no number or zero."""
  quantity = js_parse_float(js_str(value))
  return quantity if math.isfinite(quantity) and quantity != 0 else None


def _number_or_none(value: Any) -> float | None:
  return float(value) if is_number(value) else None


def _net_by_rate_from_products(purchase: ZettlePurchase) -> dict[float, float]:
  """Net per VAT rate summed from the product rows (Zettle's own öre rounding, rowTaxableAmount) plus the service charge. Empty when
  any row lacks the fields, so the caller falls back to deriving net from the tax amount."""
  net_by_rate: dict[float, float] = {}
  for product in purchase.get("products") or []:
    if _quantity_of(product.get("quantity")) is None:
      continue
    net_minor = _number_or_none(product.get("rowTaxableAmount"))
    if net_minor is None:
      return {}
    rate = _number_or_none(product.get("vatPercentage")) or 0
    net_by_rate[rate] = round_ore_double(net_by_rate.get(rate, 0) + from_minor(net_minor))
  charge = purchase.get("serviceCharge")
  if charge and is_number(charge.get("amount")):
    rate = _number_or_none(charge.get("vatPercentage")) or 0
    _, net = split_gross_vat(from_minor(charge["amount"]), rate / 100)
    net_by_rate[rate] = round_ore_double(net_by_rate.get(rate, 0) + net)
  return net_by_rate


def build_vat_breakdown(purchase: ZettlePurchase) -> list[WebshopVatBreakdownLine]:
  """Per-rate VAT from groupedVatAmounts (tax in minor units). Net per rate is taken from the product rows when they carry it (matches
  what Zettle charged to the öre); otherwise derived as tax / rate. Remainder against gross becomes a 0% bucket."""
  total = from_minor(abs(purchase["amount"]))
  grouped = purchase.get("groupedVatAmounts")
  if total == 0 or not isinstance(grouped, dict):
    return []

  net_from_rows = _net_by_rate_from_products(purchase)
  buckets: dict[float, tuple[float, float]] = {}
  for rate_key, tax_minor in grouped.items():
    if not is_number(tax_minor) or tax_minor == 0:
      continue
    rate = js_parse_float(rate_key)
    if not math.isfinite(rate) or rate <= 0:
      return []
    tax = from_minor(abs(tax_minor))
    row_net = net_from_rows.get(rate)
    net = abs(row_net) if row_net is not None else round_ore_double(tax / (rate / 100))
    bucket_net, bucket_tax = buckets.get(rate, (0.0, 0.0))
    buckets[rate] = round_ore_double(bucket_net + net), round_ore_double(bucket_tax + tax)

  breakdown = [(rate, net, tax) for rate, (net, tax) in sorted(buckets.items(), reverse=True)]
  covered = 0.0
  for _, net, tax in breakdown:
    covered = covered + net + tax
  remainder = round_ore_double(total - round_ore_double(covered))
  if remainder < -_VAT_REMAINDER_TOLERANCE:
    return []
  if remainder > _VAT_REMAINDER_TOLERANCE:
    breakdown.append((0.0, remainder, 0.0))
  return [{"rate": from_double(rate), "net": from_double(net), "tax": from_double(tax)} for rate, net, tax in breakdown]


def map_line_items(purchase: ZettlePurchase) -> list[WebshopOrderLineItem]:
  """Line snapshot: products + optional serviceCharge. Dropped if the öre sum is not |total|."""
  items: list[WebshopOrderLineItem] = []
  covered = 0.0

  def push(name: str, quantity: float, net: float, tax: float, rate: float | None) -> None:
    nonlocal covered
    covered = covered + abs(net) + abs(tax)
    items.append(
      {
        "name": name,
        "quantity": from_double(quantity),
        "total": from_double(net),
        "total_tax": from_double(tax),
        "vat_rate": None if rate is None else from_double(rate),
      }
    )

  for product in purchase.get("products") or []:
    quantity = _quantity_of(product.get("quantity"))
    if quantity is None:
      continue
    net_minor = _number_or_none(product.get("rowTaxableAmount"))
    if net_minor is None:
      return []
    # rowTaxableAmount is the row's net in minor units (signed with refunds).
    net = from_minor(net_minor)
    rate = _number_or_none(product.get("vatPercentage"))
    name = " / ".join(part for part in (product.get("name"), product.get("variantName")) if part)
    push(name or product.get("type") or "Artikel", quantity, net, net_vat(net, (rate or 0) / 100), rate)

  charge = purchase.get("serviceCharge")
  if charge and is_number(charge.get("amount")):
    rate = _number_or_none(charge.get("vatPercentage"))
    tax, net = split_gross_vat(from_minor(charge["amount"]), (rate or 0) / 100)
    stated = charge.get("quantity")
    quantity = js_parse_float(js_str("1" if stated is None else stated))
    push(charge.get("title") or "Serviceavgift", 1.0 if math.isnan(quantity) or quantity == 0 else quantity, net, tax, rate)

  # Each row's tax is re-derived from Zettle's rounded net, so net + tax can sit one öre off the row's charged gross (33.37 kr at 25%:
  # net 26.70, tax 6.68, sum 33.38). Allow that per row; anything larger means the rows do not describe this purchase and the snapshot
  # is dropped.
  total = from_minor(abs(purchase["amount"]))
  return [] if abs(round_ore_double(covered) - total) > 0.005 + 0.01 * len(items) else items


def _shared_columns(connection: Mapping[str, Any], store_scope: str, purchase: ZettlePurchase) -> dict[str, Any]:
  """What a sale's row and a refund's row have in common."""
  uuid = purchase["purchaseUUID1"]
  ms = _purchase_ms(purchase)
  date = iso_date_of(_iso(ms) if ms is not None else purchase.get("created") or purchase.get("timestamp") or "")
  payments = purchase.get("payments") or []
  method, title = payment_method_of(payments)
  number = purchase.get("globalPurchaseNumber")
  if number is None:
    number = purchase.get("purchaseNumber")
  return {
    "platform": "zettle",
    "store_scope": store_scope,
    "store_label": connection["organization_name"],
    "connection_id": connection["id"],
    "external_id": zettle_purchase_external_id(store_scope, uuid),
    "platform_order_id": uuid,
    "order_number": uuid if number is None else js_str(number),
    "order_date": date,
    "paid_date": date,
    "currency": purchase["currency"].upper(),
    "line_items": map_line_items(purchase),
    "customer_name": None,
    "customer_company": None,
    "customer_email": None,
    "customer_orgnr": None,
    "customer_country": purchase.get("country"),
    "payment_method": method,
    "payment_method_title": title,
    "gateway_reference": payments[0].get("uuid") if payments else None,
    "refunded_total": Decimal(0),
  }


def _tax_of(vat: Sequence[WebshopVatBreakdownLine]) -> float:
  total = 0.0
  for line in vat:
    total += float(line["tax"])
  return round_ore_double(total)


def map_purchase_to_webshop_rows(connection: Mapping[str, Any], store_scope: str, purchase: ZettlePurchase) -> list[WebshopOrderUpsert]:
  """One purchase as its webshop_orders upsert row: a sale, a refund, or nothing."""
  if not purchase.get("purchaseUUID1"):
    return []
  is_sale = purchase_qualifies_as_paid_sale(purchase)
  if not is_sale and not purchase_qualifies_as_refund(purchase):
    return []
  amount = from_minor(purchase["amount"])
  if amount == 0:
    return []
  reason = unsupported_reason(purchase)
  stated_vat = _number_or_none(purchase.get("vatAmount"))

  if is_sale:
    vat = build_vat_breakdown(purchase)
    row = WebshopOrderUpsert(
      **_shared_columns(connection, store_scope, purchase),
      row_type="order",
      parent_external_id=None,
      # is_paid = false keeps book-order / bulk-book from posting a row the model would book to the wrong accounts; the title says why.
      status="needs_review" if reason else "refunded" if purchase.get("refunded") else "paid",
      is_paid=reason is None,
      total=from_double(amount),
      total_tax=from_double(_tax_of(vat) if stated_vat is None else from_minor(stated_vat)),
      vat_breakdown=vat,
    )
    if reason:
      row["payment_method_title"] = _NEEDS_REVIEW_TITLES[reason]
    return [row]

  # The booking guard only protects unpaid ORDER rows, so a refund of an unsupported sale is not imported at all rather than left
  # bookable.
  if reason is not None:
    return []
  parent_uuid = purchase.get("refundsPurchaseUUID1")
  vat = [{"rate": b["rate"], "net": 0 - abs(b["net"]), "tax": 0 - abs(b["tax"])} for b in build_vat_breakdown(purchase)]
  return [
    WebshopOrderUpsert(
      **_shared_columns(connection, store_scope, purchase),
      row_type="refund",
      parent_external_id=zettle_purchase_external_id(store_scope, parent_uuid) if parent_uuid else None,
      status="refund",
      is_paid=True,
      total=from_double(-abs(amount)),
      total_tax=from_double(_tax_of(vat) if stated_vat is None else 0.0 - abs(from_minor(stated_vat))),
      vat_breakdown=vat,
    )
  ]


def _now_ms() -> float:
  return float(math.floor(time.time() * 1000))


def _instant(ms: float) -> datetime:
  return _EPOCH + timedelta(milliseconds=ms)


def _iso(ms: float) -> str:
  return _instant(ms).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def resolve_window_start_iso(connection: Mapping[str, Any]) -> str:
  """Start of the next fetch window (ISO, UTC). The cursor IS the start date: the cursor minus the 24 h overlap, never past the point
  this connection is responsible for (the connection moment, or an explicit backfill date when that is earlier). A connection with no
  cursor falls back to its own connection moment, never to a fixed number of days. The arithmetic the TS repeated here is
  api.transactions.feed_sync's."""
  window = CursorWindowConnection(cursor=connection["last_order_synced_at"], connected_at=connection["connected_at"], created_at=connection["created_at"])
  return _iso(resolve_window_start_ms(window, _CURSOR_OVERLAP_MS))


async def _claim(session: AsyncSession, repository: ZettleRepository, connection_id: str) -> bool:
  """Claim the connection before touching the rotating refresh token. Two runs (the 03:30 cron and "Synka nu", or two tabs) refreshing
  at once would make the loser's token a reused one, which Zettle answers with 400 invalid_grant and this code would read as a
  revocation."""
  now_ms = _now_ms()
  claimed = await repository.claim_sync(connection_id, now=_instant(now_ms), until=_instant(now_ms + _SYNC_LOCK_MS))
  if claimed.error is not None:
    raise RuntimeError(f"Failed to claim Zettle connection for sync: {db_message(claimed.error)}")
  await session.commit()
  return bool(claimed.rows)


async def _refresh(session: AsyncSession, repository: ZettleRepository, connection: dict[str, Any], log: Logger) -> str:
  """A fresh access token. The refresh token rotates immediately (Zettle invalidates the old one), and that write must succeed before we
  continue: losing the new token leaves only a dead refresh token for the next run and forces a reconnect."""
  tokens = await oauth.refresh_access_token(refresh_token_of(connection))
  encrypted = encrypt_credential(tokens.refresh_token)
  rotated = await repository.update_connection(connection["id"], refresh_token_encrypted=encrypted, error_message=None)
  if rotated.error is not None:
    message = db_message(rotated.error)
    log.error("failed to persist rotated Zettle refresh token", connectionId=connection["id"], message=message, code=sqlstate(rotated.error))
    raise RuntimeError(f"Failed to persist rotated Zettle refresh token: {message}")
  await session.commit()
  connection["refresh_token_encrypted"] = encrypted
  return tokens.access_token


def _build_page_rows(
  connection: Mapping[str, Any], store_scope: str, purchases: Sequence[ZettlePurchase], summary: ZettleSyncSummary
) -> list[WebshopOrderUpsert]:
  rows: list[WebshopOrderUpsert] = []
  for purchase in purchases:
    is_refund = purchase_qualifies_as_refund(purchase)
    if is_refund:
      summary.refunds_fetched += 1
    if unsupported_reason(purchase) is not None:
      if is_refund:
        summary.skipped_unsupported += 1
      elif purchase_qualifies_as_paid_sale(purchase):
        summary.needs_review += 1
    rows.extend(map_purchase_to_webshop_rows(connection, store_scope, purchase))
  return rows


async def sync_zettle_purchases(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None
) -> ZettleSyncSummary:
  """One run over the connection's window. `deadline_ms` is the absolute deadline (epoch ms) of the caller's time budget, enforced
  between pages."""
  log = log or _default_log
  summary = ZettleSyncSummary()
  if connection["status"] != "active" or not connection["refresh_token_encrypted"] or not connection["organization_uuid"]:
    return summary

  repository = ZettleRepository(session, connection["company_id"])
  if not await _claim(session, repository, connection["id"]):
    summary.locked = True
    log.info("sync already running for this connection; skipped", connectionId=connection["id"])
    return summary

  store_scope = zettle_store_scope(connection["organization_uuid"])
  run_start_ms = _now_ms()
  start_date = resolve_window_start_iso(connection)
  last_purchase_hash: str | None = None
  cursor = connection["last_order_synced_at"]
  prev_cursor_ms = (js_date_parse(cursor) or 0.0) if cursor else 0.0
  # Earliest incomplete work this run; the persisted cursor never passes it.
  failure_floor_ms = math.inf
  # True once the whole window was listed to its end (empty page or last page).
  window_exhausted = False

  async def advance_cursor(target_ms: float) -> None:
    """Monotonic, and capped by the failure floor. error_message is cleared on progress."""
    nonlocal prev_cursor_ms
    candidate_ms = min(target_ms, failure_floor_ms)
    if candidate_ms > prev_cursor_ms:
      await repository.update_connection(connection["id"], last_order_synced_at=_instant(candidate_ms), error_message=None)
      connection["last_order_synced_at"] = _iso(candidate_ms)
      prev_cursor_ms = candidate_ms
    await session.commit()

  try:
    access_token = await _refresh(session, repository, connection, log)

    while True:
      if deadline_ms is not None and _now_ms() >= deadline_ms:
        summary.deadline_reached = True
        processed = summary.inserted + summary.updated + summary.unchanged
        log.info("time budget exhausted; stopping purchase sync", connectionId=connection["id"], processed=processed)
        break

      page = await api_client.list_purchases_page(access_token, start_date=start_date, last_purchase_hash=last_purchase_hash)
      if not page.purchases:
        window_exhausted = True
        break
      summary.fetched += len(page.purchases)

      rows = _build_page_rows(connection, store_scope, page.purchases, summary)
      stamps = [ms for purchase in page.purchases if (ms := _purchase_ms(purchase)) is not None]
      if rows:
        result = await ingest.upsert_webshop_orders(session, connection["company_id"], connection["user_id"], rows)
        summary.inserted += result.inserted
        summary.updated += result.updated
        summary.unchanged += result.unchanged
        summary.frozen_flagged += result.frozen_flagged
        summary.cross_marked += result.cross_marked
        summary.errors += result.errors
        if result.errors > 0 and stamps:
          failure_floor_ms = min(failure_floor_ms, min(stamps) - 1000)

      await advance_cursor(max(stamps, default=0.0))

      if not page.has_more:
        window_exhausted = True
        break
      last_purchase_hash = page.last_purchase_hash

      if summary.fetched >= _MAX_PURCHASES_PER_RUN:
        log.warning("purchase cap reached; remaining purchases resume next run", connectionId=connection["id"], cap=_MAX_PURCHASES_PER_RUN)
        break

    if window_exhausted:
      await advance_cursor(run_start_ms)
  except Exception as error:
    if not (api_client.is_revoked_credentials_error(error) or oauth.is_revoked_oauth_error(error)):
      raise
    summary.revoked = True
    await repository.revoke_connection(connection["id"], "Zettle avvisade anslutningen. Anslut kontot igen.")
    log.warning("credentials revoked upstream; connection flipped to revoked", connectionId=connection["id"])
    return summary
  finally:
    # A statement that failed outside a savepoint would refuse the release too, and leave the connection claimed.
    await recover_transaction(session)
    await repository.update_connection(connection["id"], sync_lock_until=_EPOCH)
    await session.commit()

  log.info("zettle purchase sync done", connectionId=connection["id"], **summary.to_wire())
  return summary
