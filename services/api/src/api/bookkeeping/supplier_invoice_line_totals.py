"""How far a supplier invoice's document total may sit from its lines incl. VAT (port of
src/lib/bookkeeping/supplier-invoice-line-totals.ts), and reading extracted line amounts as including VAT.

A gap larger than the tolerance means the lines or the total are wrong, and registering the invoice anyway leaves the
reskontra (supplier_invoices.total) apart from what the registration verifikat credits on 2440: the lines plus their
VAT. Lines are dicts with {line_total, vat_amount} (and unit_price for the gross reading). The arithmetic is the TS's, in
doubles; amounts leave as Decimal.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from api.bookkeeping.gross_split import gross_vat
from api.money import Number, from_double, js_math_round, round_ore, round_ore_double, to_double

SUPPLIER_INVOICE_TOTALS_TOLERANCE = 0.5
"""Half a krona, the öresavrundning bound; each line adds half an öre, because each staged line rounds its own VAT while
the document computes VAT on the sum per rate (120 lines of 9.98 at 25 % carry 300.00 against the document's 299.40)."""

_PER_LINE_VAT_ROUNDING = 0.005
# A long invoice never hides a real error.
_TOLERANCE_CAP = 2.0


class PrintedLineAmount(TypedDict):
  """A line as the document prints it: the extracted amount (lineTotal), the VAT rate the document applies to it as a
  decimal fraction (0 for none), and whether that is a Swedish rate (deductible ingående moms on 2641); VAT at a foreign
  rate is not deductible here and stays in the cost."""

  amount: Number
  rate: Number
  deductible: bool


class LinesReadAsGross(TypedDict):
  """The lines read as gross, the printed amounts together (incl. VAT) and the VAT inside them, deductible or not."""

  lines: list[dict[str, Any]]
  gross_sum: Decimal
  vat_sum: Decimal


def supplier_invoice_totals_tolerance(line_count: int) -> float:
  """supplierInvoiceTotalsTolerance: the tolerance for an invoice of `line_count` lines."""
  tolerance = SUPPLIER_INVOICE_TOTALS_TOLERANCE + _PER_LINE_VAT_ROUNDING * max(0, line_count)
  return min(js_math_round(tolerance * 1000) / 1000, _TOLERANCE_CAP)


def supplier_invoice_lines_incl_vat(lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """supplierInvoiceLinesInclVat: the lines plus their VAT, to the öre: what the registration credits 2440."""
  total = 0.0
  for line in lines:
    total = total + to_double(line["line_total"]) + to_double(line["vat_amount"])
  return round_ore(total)


def supplier_invoice_totals_gap(total: Number, lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """supplierInvoiceTotalsGap: the document total minus the lines incl. VAT. Positive when the lines fall short."""
  return round_ore(round_ore_double(to_double(total)) - to_double(supplier_invoice_lines_incl_vat(lines)))


def exceeds_supplier_invoice_totals_tolerance(gap: Number, line_count: int) -> bool:
  """exceedsSupplierInvoiceTotalsTolerance: a gap larger than rounding can explain for an invoice of `line_count`
  lines."""
  return abs(round_ore_double(to_double(gap))) > supplier_invoice_totals_tolerance(line_count)


def read_supplier_invoice_lines_as_gross(
  lines: Sequence[Mapping[str, Any]], printed: Sequence[PrintedLineAmount], total: Number, document_vat: Number
) -> LinesReadAsGross | None:
  """readSupplierInvoiceLinesAsGross: read extracted line amounts as INCLUDING VAT (feedback seq 983757).

  An extraction is meant to carry each line excluding VAT, but a document that only prints gross line amounts came
  through with the gross in lineTotal, and staging added the rate on top again. This reading is taken only when the
  document itself says so: the printed amounts sum to the document total AND the VAT inside them, line by line at each
  line's own rate, matches the document's VAT, both within the rounding tolerance. A line at a Swedish rate then becomes
  net = amount - VAT, so net + VAT is the printed amount exactly; a line at a foreign rate keeps the whole printed amount
  as cost. None when either test fails or there is no VAT to split out: the caller refuses instead of guessing.

  `printed[i]` describes `lines[i]`; the other fields of each line are kept, and its unit price scales with the line."""
  if len(printed) != len(lines):
    return None
  amounts = [to_double(line["amount"]) for line in printed]
  vats_inside = [gross_vat(amount, to_double(line["rate"])) for amount, line in zip(amounts, printed, strict=True)]
  gross_total = vat_total = 0.0
  for amount, vat in zip(amounts, vats_inside, strict=True):
    gross_total += amount
    vat_total += vat
  gross_sum, vat_sum = round_ore_double(gross_total), round_ore_double(vat_total)
  if vat_sum <= 0:
    return None
  if exceeds_supplier_invoice_totals_tolerance(round_ore_double(to_double(total)) - gross_sum, len(lines)):
    return None
  if exceeds_supplier_invoice_totals_tolerance(vat_sum - round_ore_double(to_double(document_vat)), len(lines)):
    return None
  read = []
  for line, amount, inside, as_printed in zip(lines, amounts, vats_inside, printed, strict=True):
    vat = inside if as_printed["deductible"] else 0.0
    line_total = round_ore_double(amount - vat)
    before = to_double(line["line_total"])
    unit_price = to_double(line["unit_price"])
    if before != 0:
      unit_price = round_ore_double(unit_price * (line_total / before))
    read.append({**line, "line_total": from_double(line_total), "unit_price": from_double(unit_price), "vat_amount": from_double(vat)})
  return {"lines": read, "gross_sum": from_double(gross_sum), "vat_sum": from_double(vat_sum)}
