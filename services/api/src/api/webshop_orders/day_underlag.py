"""Dagssammanställning: the underlag of a day booking (book_day.py), one verifikat for a store's orders and refunds of one day and
payment method (port of src/lib/webshop-orders/day-underlag.tsx, ported early by webshops.api.07).

BFL 5 kap 6 § lets likartade affärshändelser share a gemensam verifikation, and BFNAR 2013:2 p. 6.1 counts similar affärshändelser
on the same day among them. The verifikat itself only carries the summed lines, so this document lists every order it covers
(number, date, country, amount, VAT) to keep each one traceable to the store's own order; the order rows stay linked to the
verifikat (webshop_orders.journal_entry_id) as well.

Swedish-only on purpose: underlag is räkenskapsinformation, like the orderunderlag (order_underlag.py).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.common.pdf.number_text import pdf_amount
from api.common.pdf.render import render_pdf
from api.common.shared_types import CreateJournalEntryLineInput
from api.currency.currency_utils import is_ledger_currency, sek_of_foreign
from api.money import round_ore
from api.webshop_orders.order_underlag import PLATFORM_LABELS, TEMPLATES_DIR

DAY_UNDERLAG_FILENAME_PREFIX = "Dagssammanstallning"
"""Every day summary file name starts with this."""


@dataclass(frozen=True, slots=True)
class DayUnderlagRow:
  order_number: str
  kind: Literal["Order", "Återbetalning"]
  paid_date: str
  country: str
  currency: str
  total: Decimal
  """In the order's currency, signed (negative on refunds)."""
  total_sek: Decimal
  """In SEK as booked, signed."""
  vat_sek: Decimal

  @property
  def is_foreign(self) -> bool:
    return not is_ledger_currency(self.currency)


@dataclass(frozen=True, slots=True)
class DayUnderlagLine:
  account: str
  debit: Decimal
  credit: Decimal


@dataclass(frozen=True, slots=True)
class DayUnderlagModel:
  """Everything the PDF renders."""

  platform_label: str
  store_label: str
  date: str
  payment_method: str
  rows: list[DayUnderlagRow]
  order_count: int
  refund_count: int
  total_sek: Decimal
  vat_sek: Decimal
  lines: list[DayUnderlagLine]
  total_debit: Decimal
  total_credit: Decimal
  voucher_label: str | None


def order_gross_sek(order: Mapping[str, Any]) -> Decimal:
  """The order's gross in SEK as its payment line books it (FX already resolved)."""
  return round_ore(order["total"] if is_ledger_currency(order["currency"].upper()) else order["total_sek"] or 0)


def order_vat_sek(order: Mapping[str, Any]) -> Decimal:
  """The order's VAT in SEK at its rate."""
  if is_ledger_currency(order["currency"].upper()):
    return round_ore(order["total_tax"])
  return round_ore(sek_of_foreign(order["total_tax"], order["exchange_rate"] or 0))


def _day_row(order: Mapping[str, Any]) -> DayUnderlagRow:
  country = order["customer_country"]
  return DayUnderlagRow(
    order_number=order["order_number"],
    kind="Återbetalning" if order["row_type"] == "refund" else "Order",
    paid_date=order["order_date"] if order["paid_date"] is None else order["paid_date"],
    country="-" if country is None else country.upper(),
    currency=order["currency"].upper(),
    total=round_ore(order["total"]),
    total_sek=order_gross_sek(order),
    vat_sek=order_vat_sek(order),
  )


def build_day_underlag_model(
  *,
  platform: str,
  store_label: str,
  date: str,
  payment_method: str,
  orders: Sequence[Mapping[str, Any]],
  lines: Sequence[CreateJournalEntryLineInput],
  voucher_label: str | None,
) -> DayUnderlagModel:
  """buildDayUnderlagModel: the render model. Pure."""
  rows = [_day_row(order) for order in orders]
  booked = [
    DayUnderlagLine(account=line["account_number"], debit=round_ore(line["debit_amount"] or 0), credit=round_ore(line["credit_amount"] or 0)) for line in lines
  ]
  refunds = sum(row.kind == "Återbetalning" for row in rows)
  zero = Decimal(0)
  return DayUnderlagModel(
    platform_label=PLATFORM_LABELS.get(platform, platform),
    store_label=store_label,
    date=date,
    payment_method=payment_method,
    rows=rows,
    order_count=len(rows) - refunds,
    refund_count=refunds,
    total_sek=sum((row.total_sek for row in rows), zero),
    vat_sek=sum((row.vat_sek for row in rows), zero),
    lines=booked,
    total_debit=sum((line.debit for line in booked), zero),
    total_credit=sum((line.credit for line in booked), zero),
    voucher_label=voucher_label,
  )


def day_underlag_filename(model: DayUnderlagModel) -> str:
  return f"{DAY_UNDERLAG_FILENAME_PREFIX}_{model.platform_label}_{model.date}_{model.payment_method}.pdf"


@dataclass(frozen=True, slots=True)
class RenderedDayUnderlag:
  bytes: bytes
  filename: str


async def render_webshop_day_underlag_pdf(model: DayUnderlagModel, company: Mapping[str, Any], generated_at: str) -> RenderedDayUnderlag:
  """renderWebshopDayUnderlagPdf. `company`: company_name and org_number, header context only."""
  context = {"model": model, "company": company, "generated_at": generated_at, "money": pdf_amount}
  return RenderedDayUnderlag(bytes=await render_pdf("day_underlag.html", context, [TEMPLATES_DIR]), filename=day_underlag_filename(model))
