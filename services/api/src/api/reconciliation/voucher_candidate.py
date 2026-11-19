""" "Could this bank row be settled by one of these vouchers?" (port of src/lib/reconciliation/voucher-candidate.ts).

The coarse first pass the server matcher opens with, not the matcher itself: it answers whether the reconciliation
surface has anything to offer for a row at all. A row it says no to is not reconciliation work, it is an unbooked
affärshändelse, and belongs on the bookkeeping surface instead of a picker that holds nothing for it.

Nothing in Accounted imports it outside its test; it lives here beside the ledgerLineAmountIn port it reads
(DECISIONS.md, reconciliation.api.04). The comparison runs on the doubles the TS held.
"""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.bookkeeping.ledger_line_amount import ledger_line_amount_in
from api.money import js_math_round, to_double

# The minimum a ledger line has to expose: debit_amount, credit_amount and optionally currency / amount_in_currency
# (the TS's CandidateLine = LedgerLineAmount; numerics may arrive as strings).
CandidateLine = Mapping[str, Any]


def has_voucher_candidate(amount: Decimal | float | int, lines: Sequence[CandidateLine], currency: str) -> bool:
  """hasVoucherCandidate: True when at least one line could settle `amount` on an account reconciled in `currency`.

  Direction: money in (amount > 0) is settled by a debit on the bank account, money out by a credit; the line's
  amount from ledger_line_amount_in is already signed like a bank movement. Amount: equal to the öre, compared as
  integer öre. A line with no amount in `currency` (a foreign account whose rows hold no FX figure) never settles
  anything."""
  value = to_double(amount)
  if not math.isfinite(value) or value == 0:
    return False
  target_ore = js_math_round(abs(value) * 100)
  for line in lines:
    line_amount = ledger_line_amount_in(line, currency)
    if line_amount is None:
      continue
    signed = to_double(line_amount)
    # Opposite sign, or zero: cannot settle this row.
    if (signed <= 0) if value > 0 else (signed >= 0):
      continue
    if js_math_round(abs(signed) * 100) == target_ore:
      return True
  return False
