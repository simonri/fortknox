"""src/lib/invoices/quote-partial-invoice.ts (ported early by invoicing.delta.03): invoicing a quote (offert) in parts
(crm#1196): a fixed-price job billed 50 % at acceptance and 50 % at delivery, or 30/30/40, from ONE quote.

There is no ledger of parts. Invoiced so far is the net of the live invoices converted from the quote
(invoices.converted_from_id); a cancelled invoice frees its part again. The database refuses a conversion that would
take the invoices past the quote's net (invoices_converted_source_guard), so two concurrent conversions cannot both
bill the rest.

Shape of a part invoice: every product line of the quote, in its own position, with its own VAT rate, revenue account,
article and dimensions, billing its share of the line's net as one unit (the quote's discount is already in the line
net). VAT is computed per line on that share, so the beskattningsunderlag per skattesats on the invoice is exact (ML 17
kap 24 § p.9-11), and the invoice notes say which part of which quote it bills (p.7).

The last part takes the remainder: each group of lines that books alike (VAT rate, revenue account, article,
dimensions) gets exactly what its earlier parts left, so the parts sum to the quote to the öre per rate.

The math runs on the TS's doubles; a caller writes the results as numeric.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.common.format import intl_decimal
from api.invoices.line_amounts import compute_line_vat
from api.invoices.pdf_parts import format_pdf_amount, format_pdf_currency
from api.invoices.quote_status import QuoteInvoicingProgress, quote_invoicing_progress
from api.money import ORE_TOLERANCE, round_ore_double, sum_ore, to_double

# A quote line, a live conversion ({status, subtotal, items}) and a part line are rows as PostgREST's JSON.
type Row = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class QuoteInvoicePart:
  """Which part of a quote to invoice: a percent of its net, or a net amount."""

  percent: float | None = None
  amount: float | None = None


@dataclass(frozen=True, slots=True)
class ResolvedQuotePart:
  ok: bool
  progress: QuoteInvoicingProgress
  amount: float = 0.0
  # The part is everything not yet invoiced.
  rest: bool = False
  code: Literal["INVOICE_QUOTE_ALREADY_INVOICED", "INVOICE_QUOTE_PART_OUT_OF_RANGE"] | None = None
  requested: float | None = None


def _sum(values: Sequence[Any]) -> float:
  return to_double(sum_ore(values))


def resolve_quote_part(quote: Row, conversions: Sequence[Row] | None, part: QuoteInvoicePart | None = None) -> ResolvedQuotePart:
  """The net amount the next invoice from a quote bills.

  No part: everything not yet invoiced (the whole quote the first time). A percent is of the quote's net, not of what
  remains: "50 %" twice invoices the quote once. A request within rounding of what remains is the remainder: each
  earlier part rounded to the öre, so 30 % + 30 % + 40 % of 100,01 is 30,00 + 30,00 + 40,01. Half an öre per invoice is
  the most that rounding can have moved it, so the band cannot swallow a real difference."""
  progress = quote_invoicing_progress(quote, conversions)
  if progress.fully_invoiced:
    return ResolvedQuotePart(ok=False, code="INVOICE_QUOTE_ALREADY_INVOICED", progress=progress)
  if part is None:
    return ResolvedQuotePart(ok=True, amount=progress.remaining, rest=True, progress=progress)

  if part.percent is not None:
    requested = round_ore_double((progress.quote_subtotal * to_double(part.percent)) / 100)
  else:
    requested = round_ore_double(to_double(part.amount or 0))
  slack = float(ORE_TOLERANCE) * (progress.invoice_count + 1) + 1e-9
  if progress.remaining > 0 and abs(requested - progress.remaining) <= slack:
    return ResolvedQuotePart(ok=True, amount=progress.remaining, rest=True, progress=progress)
  if requested <= 0 or requested > progress.remaining:
    return ResolvedQuotePart(ok=False, code="INVOICE_QUOTE_PART_OUT_OF_RANGE", progress=progress, requested=requested)
  return ResolvedQuotePart(ok=True, amount=requested, rest=False, progress=progress)


def _is_product(line: Row) -> bool:
  return line.get("line_type") != "text"


def _booking_key(line: Row) -> str:
  """Lines that book alike share a key: what they bill can move between them without changing a verifikat."""
  dims = sorted([k, v] for k, v in (line.get("dimensions") or {}).items() if v is not None and v != "")
  return json.dumps([to_double(line.get("vat_rate") or 0), line.get("revenue_account"), str(line["article_id"]) if line.get("article_id") else None, dims])


def split_by_weight(amount: float, weights: Sequence[float]) -> list[float]:
  """Split `amount` over `weights` in proportion, to the öre, summing exactly to `amount`: the rounding difference
  lands on the heaviest weight (all of it when the weights sum to zero)."""
  if not weights:
    return []
  heaviest = max(range(len(weights)), key=lambda i: abs(weights[i]))
  total = _sum(weights)
  shares = [0.0 for _ in weights] if total == 0 else [round_ore_double((amount * weight) / total) for weight in weights]
  shares[heaviest] = round_ore_double(shares[heaviest] + round_ore_double(amount - _sum(shares)))
  return shares


def _remainder_by_group(product: Sequence[Row], conversions: Sequence[Row], amount: float) -> list[float] | None:
  """The remainder per booking group, or None when the earlier invoices cannot be attributed to the quote's lines (a
  converted draft was edited onto a rate or account the quote does not have): the caller then splits the rest in
  proportion instead."""
  group_totals: dict[str, float] = {}
  for line in product:
    key = _booking_key(line)
    group_totals[key] = round_ore_double(group_totals.get(key, 0.0) + to_double(line["line_total"]))
  invoiced_by_group: dict[str, float] = {}
  for conversion in conversions:
    if conversion.get("status") == "cancelled":
      continue
    for item in conversion.get("items") or []:
      if not _is_product(item):
        continue
      key = _booking_key(item)
      net = to_double(item.get("line_total") or 0)
      if key not in group_totals:
        if net != 0:
          return None
        continue
      invoiced_by_group[key] = round_ore_double(invoiced_by_group.get(key, 0.0) + net)
  remainders = {key: round_ore_double(total - invoiced_by_group.get(key, 0.0)) for key, total in group_totals.items()}
  if abs(_sum(list(remainders.values())) - amount) > float(ORE_TOLERANCE):
    return None

  shares = [0.0] * len(product)
  for key, remainder in remainders.items():
    members = [index for index, line in enumerate(product) if _booking_key(line) == key]
    for index, share in zip(members, split_by_weight(remainder, [to_double(product[i]["line_total"]) for i in members]), strict=True):
      shares[index] = share
  return shares


def build_quote_part_lines(*, lines: Sequence[Row], amount: float, rest: bool, conversions: Sequence[Row]) -> list[dict[str, Any]]:
  """The invoice_items rows (without invoice_id) of a part invoice billing `amount` of the quote. Text lines are kept
  in place so the invoice reads like the quote; a product line whose share is zero is left out."""
  ordered = sorted(lines, key=lambda line: line["sort_order"])
  product = [line for line in ordered if _is_product(line)]
  shares = _remainder_by_group(product, conversions, amount) if rest else None
  if shares is None:
    shares = split_by_weight(amount, [to_double(line["line_total"]) for line in product])
  share_of = iter(shares)

  out: list[dict[str, Any]] = []
  for line in ordered:
    if not _is_product(line):
      out.append(
        {
          "sort_order": len(out),
          "line_type": "text",
          "description": line["description"],
          "quantity": 0,
          "unit": "",
          "unit_price": 0.0,
          "discount_percent": 0,
          "line_total": 0.0,
          "vat_rate": 0.0,
          "vat_amount": 0.0,
          "revenue_account": None,
          "article_id": None,
          "article_number": None,
          "sales_order_item_id": None,
          "dimensions": {},
        }
      )
      continue
    share = next(share_of)
    if share == 0:
      continue
    vat_rate = to_double(line.get("vat_rate") or 0)
    out.append(
      {
        "sort_order": len(out),
        "line_type": "product",
        "description": line["description"],
        "quantity": 1,
        "unit": "st",
        "unit_price": share,
        "discount_percent": 0,
        "line_total": share,
        "vat_rate": vat_rate,
        "vat_amount": compute_line_vat(share, vat_rate),
        "revenue_account": line.get("revenue_account"),
        "article_id": line.get("article_id"),
        "article_number": line.get("article_number"),
        "sales_order_item_id": None,
        "dimensions": line.get("dimensions") or {},
      }
    )
  return out


def quote_part_totals(lines: Sequence[Row]) -> dict[str, float]:
  """Header totals of a part invoice: the sum of its lines, as the invoice builder sums them."""
  product = [line for line in lines if _is_product(line)]
  subtotal = _sum([line["line_total"] for line in product])
  vat_amount = _sum([line["vat_amount"] for line in product])
  return {"subtotal": subtotal, "vat_amount": vat_amount, "total": round_ore_double(subtotal + vat_amount)}


def quote_part_note(
  *, language: Literal["sv", "en"], quote_number: str | None, quote_subtotal: Any, amount: float, invoiced_before: float, currency: str
) -> str:
  """The sentence a part invoice carries in its notes, in the document's language: which quote, how much of it, and
  what was invoiced before."""
  number = quote_number or ""
  subtotal = to_double(quote_subtotal)
  percent = f" ({_format_percent((amount / subtotal) * 100, language)})" if subtotal > 0 else ""
  part = format_pdf_amount(amount, language)
  whole = format_pdf_currency(subtotal, currency, language)
  before = format_pdf_currency(invoiced_before, currency, language)
  if language == "en":
    return f"Partial invoice of quote {number}: {part} of {whole} excl. VAT{percent}." + (f" Previously invoiced: {before}." if invoiced_before > 0 else "")
  return f"Delfakturering av offert {number}: {part} av {whole} exkl. moms{percent}." + (f" Tidigare fakturerat: {before}." if invoiced_before > 0 else "")


def _format_percent(value: float, language: str) -> str:
  formatted = intl_decimal(round_ore_double(value), locale="en-US" if language == "en" else "sv-SE", maximum_fraction_digits=2)
  return f"{formatted}%" if language == "en" else f"{formatted} %"
