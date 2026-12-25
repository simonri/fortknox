"""Total-first entry of a supplier invoice: port of the half of src/lib/supplier-invoices/total-first.ts the server reads.

The rest of the file (the fill, the cross-check, the moms guidance) is the web editor's own and lives in
apps/web/src/lib/supplier-invoices/total-first.ts only.
"""

from api.bookkeeping.gross_split import split_gross_vat
from api.invoices.rounding import get_display_total
from api.money import Number, round_ore_double, to_double


def row_net_from_invoice_totals(*, total: Number, vat: Number | None, rate: Number, reverse_charge: bool) -> float:
  """rowNetFromInvoiceTotals: the net of the single kontering row, from what the invoice says.

  The invoice's own moms decides the net when it is given: moms / sats reproduces that moms to the öre at 25, 12 and
  6 %, so whatever is left between the rows and the total is the supplier's öresavrundning, not a skewed moms. Without
  a moms the total is split by the sats. Reverse charge and a 0 % row carry no moms: the whole invoice is the net.
  """
  gross, share = to_double(total), to_double(rate)
  stated = None if vat is None else to_double(vat)
  if reverse_charge or not share > 0 or stated == 0:
    return gross
  if stated is not None:
    return round_ore_double(stated / share)
  return split_gross_vat(gross, share)[1]


def is_whole_krona_rounding_of(exact_total: Number, invoice_total: Number | None, currency: str) -> bool:
  """isWholeKronaRoundingOf: whether the invoice's total is the rows' exact total rounded to whole kronor (SEK only),
  by the rounding the invoice is booked and displayed with (get_display_total)."""
  if invoice_total is None:
    return False
  rounded = get_display_total({"total": exact_total, "currency": currency, "ore_rounding": True}, None)
  return rounded["applies"] and to_double(rounded["displayed"]) == to_double(invoice_total)
