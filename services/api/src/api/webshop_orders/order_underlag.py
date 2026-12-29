"""Orderunderlag for a booked webshop order (src/lib/webshop-orders/order-underlag.tsx, issue #1881; ported early by
webshops.api.01).

The booking verifikat only carries the VAT split, so without this document the archived affärshändelse loses everything
the sync already knows: product lines, customer, payment method. BFL 5 kap 7 § requires the verifikation to rest on
underlag that shows what the affärshändelse was; this renders it from the stored webshop_orders row and archives it on the
verifikat through the same WORM document path the issued-invoice PDF uses. Swedish only: underlag is räkenskapsinformation.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping import document_service
from api.bookkeeping.link_stamp import link_basis_columns
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number
from api.common.pdf.number_text import pdf_amount
from api.common.pdf.render import render_pdf
from api.logging import Logger
from api.money import round_ore, to_double
from api.webshop_orders.booking_lines import fallback_vat_breakdown

TEMPLATES_DIR = Path(__file__).parent / "templates"

# Every orderunderlag file name starts with this, order and refund alike: how a retry recognises the document it already
# archived on a verifikat.
ORDER_UNDERLAG_FILENAME_PREFIX = "Orderunderlag"

PLATFORM_LABELS = {"woocommerce": "WooCommerce", "shopify": "Shopify", "zettle": "Zettle", "kustom": "Kustom"}


@dataclass(frozen=True, slots=True)
class OrderUnderlagLine:
  name: str
  quantity: float
  net: Decimal  # excl. VAT, in the order's currency, signed as stored
  tax: Decimal
  vat_rate_label: str  # '25%' | '12%' | '6%' | '0%' | '-' (unresolved rate)


@dataclass(frozen=True, slots=True)
class OrderUnderlagVatRow:
  rate_label: str
  net: Decimal
  tax: Decimal
  gross: Decimal


@dataclass(frozen=True, slots=True)
class OrderUnderlagModel:
  """Everything the PDF renders."""

  title: str
  is_refund: bool
  order_number: str
  platform_label: str
  store_label: str | None
  order_date: str
  paid_date: str | None
  status: str
  customer_lines: list[str]  # shown under "Kund"; empty when the store sent none
  payment_method: str | None
  gateway_reference: str | None
  currency: str
  lines: list[OrderUnderlagLine]
  vat_rows: list[OrderUnderlagVatRow]  # signed like the row (negative on refunds)
  total_net: Decimal
  total_tax: Decimal
  total_gross: Decimal
  # SEK conversion facts for non-SEK orders; None when SEK or unresolved.
  total_sek: Decimal | None
  exchange_rate: Decimal | None


def _day(value: Any) -> str | None:
  return None if value is None else str(value)


def _vat_rate_label(rate: Any) -> str:
  return "-" if rate is None else f"{js_number(to_double(rate))}%"


def build_order_underlag_model(order: Mapping[str, Any]) -> OrderUnderlagModel:
  """buildOrderUnderlagModel: the render model of a stored order row. Pure; refund rows keep their negative signs so the
  underlag reads like the money movement it documents."""
  is_refund = order["row_type"] == "refund"
  currency = order["currency"].upper()
  is_sek = currency == "SEK"

  # Refund rows store the breakdown as positive magnitudes (direction lives in row_type): the sign is re-applied. Order
  # rows keep the buckets as stored, which are signed there (a discount bucket carries a negative net).
  def signed(amount: Any) -> Decimal:
    return round_ore(-abs(amount) if is_refund else amount)

  vat_rows = []
  for bucket in order["vat_breakdown"] or fallback_vat_breakdown(order["total"], order["total_tax"]):
    net, tax = signed(bucket["net"]), signed(bucket["tax"])
    vat_rows.append(OrderUnderlagVatRow(rate_label=_vat_rate_label(bucket["rate"]), net=net, tax=tax, gross=round_ore(net + tax)))

  total_gross, total_tax = round_ore(order["total"]), round_ore(order["total_tax"])
  country = order["customer_country"]
  customer_lines = [order["customer_company"], order["customer_name"], order["customer_email"], f"Land: {country.upper()}" if country else None]

  return OrderUnderlagModel(
    title="Orderunderlag: återbetalning" if is_refund else "Orderunderlag",
    is_refund=is_refund,
    order_number=order["order_number"],
    platform_label=PLATFORM_LABELS.get(order["platform"], order["platform"]),
    store_label=order["store_label"] or order["store_scope"] or None,
    order_date=str(order["order_date"]),
    paid_date=_day(order["paid_date"]),
    status=order["status"],
    customer_lines=[line for line in customer_lines if line],
    payment_method=order["payment_method_title"] or order["payment_method"] or None,
    gateway_reference=order["gateway_reference"],
    currency=currency,
    lines=[
      OrderUnderlagLine(
        name=item["name"],
        quantity=item["quantity"],
        net=round_ore(item["total"]),
        tax=round_ore(item["total_tax"]),
        vat_rate_label=_vat_rate_label(item.get("vat_rate")),
      )
      for item in order["line_items"] or []
    ],
    vat_rows=vat_rows,
    total_net=round_ore(total_gross - total_tax),
    total_tax=total_tax,
    total_gross=total_gross,
    total_sek=None if is_sek or order["total_sek"] is None else round_ore(order["total_sek"]),
    exchange_rate=None if is_sek else order["exchange_rate"],
  )


def order_underlag_filename(model: OrderUnderlagModel) -> str:
  """orderUnderlagFilename: upload_document sanitizes the storage key itself."""
  kind = f"{ORDER_UNDERLAG_FILENAME_PREFIX}_aterbetalning" if model.is_refund else ORDER_UNDERLAG_FILENAME_PREFIX
  return f"{kind}_{model.order_number}_{model.order_date}.pdf"


@dataclass(frozen=True, slots=True)
class RenderedOrderUnderlag:
  bytes: bytes
  filename: str


async def render_webshop_order_underlag_pdf(session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any]) -> RenderedOrderUnderlag:
  """renderWebshopOrderUnderlagPdf: one order row's orderunderlag PDF, storing nothing. The document
  archive_webshop_order_underlag files is this one, so the booking dialog's preview shows exactly what booking archives."""
  model = build_order_underlag_model(order)
  # Header context only; the underlag is valid without it.
  settings = await attempt(session, "SELECT company_name, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  context = {
    "model": model,
    "company": settings.first or {"company_name": None, "org_number": None},
    "generated_at": today_iso_stockholm(),
    "money": pdf_amount,
    "number": lambda value: js_number(to_double(value)),
  }
  pdf = await render_pdf("order_underlag.html", context, [TEMPLATES_DIR])
  return RenderedOrderUnderlag(bytes=pdf, filename=order_underlag_filename(model))


@dataclass(frozen=True, slots=True)
class ArchiveOrderUnderlagResult:
  ok: bool
  document_id: str | None


async def archive_webshop_order_underlag(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, order: Mapping[str, Any], journal_entry_id: str, log: Logger
) -> ArchiveOrderUnderlagResult:
  """archiveWebshopOrderUnderlag: render the orderunderlag and archive it on the just-committed verifikat. Never raises:
  the booking is already immutable, so a failure is logged and answered as ok=False. The verifikat then stays on the
  "saknar underlag" worklist (webshop_order is a needs-doc source type), where the user attaches one by hand or retries."""
  try:
    rendered = await render_webshop_order_underlag_pdf(session, company_id, order)
    async with session.begin_nested():
      document = await document_service.upload_document(
        session,
        user_id,
        company_id,
        {"name": rendered.filename, "buffer": rendered.bytes, "type": "application/pdf"},
        {
          "upload_source": "system",
          "journal_entry_id": journal_entry_id,
          # The order's own underlag on the order's own verifikat.
          "linkBasis": link_basis_columns("system_derived"),
          # Self-generated from structured data: nothing to extract.
          "extractionOwner": "none",
        },
      )
    return ArchiveOrderUnderlagResult(ok=True, document_id=str(document["id"]))
  except Exception as err:
    log.error("failed to archive webshop order underlag", error=repr(err), orderId=str(order["id"]), journalEntryId=journal_entry_id)  # noqa: TRY400
    return ArchiveOrderUnderlagResult(ok=False, document_id=None)
