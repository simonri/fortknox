"""sekBookedSettlement of src/lib/invoices/voucher-matching-shared.ts (ported early by invoicing.delta.12): the RPCs'
SEK-booked settlement gate (link_invoice_to_voucher and link_supplier_invoice_to_voucher) as ONE predicate for the link
validators and the candidate search, so the search never offers a voucher the link refuses and never hides one it accepts
(feedback seq 930807: a USD invoice paid by an SIE-imported voucher with its 2440 debit in SEK linked fine by hand, yet no
candidate was ever proposed)."""

import math
from collections.abc import Mapping, Sequence
from typing import Any

from api.bookkeeping.fx_settlement import fx_deviation_too_large
from api.currency.currency_utils import sek_of_foreign
from api.money import round_ore_double, to_double


def _rate(value: Any) -> float:
  """Number(exchangeRate): null is 0, an unreadable text NaN."""
  if value is None:
    return 0.0
  try:
    return to_double(value)
  except (TypeError, ValueError, ArithmeticError):
    return math.nan


def sek_booked_settlement(side_lines: Sequence[Mapping[str, Any]], invoice_currency: str, exchange_rate: Any, remaining_amount: float) -> dict[str, Any]:
  """Whether a foreign invoice is settled by a voucher whose settlement side is booked in kronor. `side_lines` carry
  `currency`, `amount_in_currency` and `sideSek`, the SEK ledger amount on the settlement side.

  Counted per LINE exactly as the RPC does: zero lines readable in the invoice's currency (a line labelled with it whose
  amount_in_currency is 0 still counts as readable, because its real SEK movement is not in the SEK total), zero lines
  labelled with a third currency, a positive SEK total, a sane exchange_rate, and that SEK total within 10 % of
  remaining x rate. Returns `{eligible: True, sekTotal, bookedSek}`, or `{eligible: False, reason}` with the two sums when
  the reason is fx_deviation_too_large."""
  readable_count = 0
  sek_side_total = 0.0
  foreign_label_count = 0
  for line in side_lines:
    side_sek = to_double(line["sideSek"])
    if not side_sek > 0:
      continue
    if line["currency"] == invoice_currency and line["amount_in_currency"] is not None:
      readable_count += 1
    elif (line["currency"] if line["currency"] is not None else "SEK") == "SEK":
      sek_side_total += side_sek
    else:
      foreign_label_count += 1
  rate = _rate(exchange_rate)
  if not (invoice_currency != "SEK" and readable_count == 0 and foreign_label_count == 0 and sek_side_total > 0 and 0 < rate < 100000):
    return {"eligible": False, "reason": "not_eligible"}
  sek_total = round_ore_double(sek_side_total)
  booked_sek = to_double(sek_of_foreign(remaining_amount, rate))
  if fx_deviation_too_large(sek_total, booked_sek):
    return {"eligible": False, "reason": "fx_deviation_too_large", "sekTotal": sek_total, "bookedSek": booked_sek}
  return {"eligible": True, "sekTotal": sek_total, "bookedSek": booked_sek}
