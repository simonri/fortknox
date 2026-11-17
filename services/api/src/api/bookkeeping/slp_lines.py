"""Särskild löneskatt på pensionskostnader (SLP), SLF 1991:687 (port of lib/bookkeeping/slp-lines.ts).

A leaf: the booking engine, the supplier-invoice entries and the bokslut calculator share the rate and the line pair.
The amount is computed in the TS's doubles and booked as the Decimal of the double's shortest digits.
"""

import re
from decimal import Decimal
from typing import Any

from api.money import Number, from_double, round_ore_double, to_double

SLP_RATE = 0.2426
"""Särskild löneskatt på pensionskostnader, 24.26 % per SLF 1991:687."""

_SLP_PENSION_ACCOUNT = re.compile(r"741[0-9]")


def is_slp_pension_account(account_number: str) -> bool:
  """BAS 7410-7419 (pensionsförsäkringspremier m.m.): the costs that carry SLP when flagged on a supplier invoice line.
  `/^741\\d$/` matched as JS does (ASCII digits, no trailing newline)."""
  return _SLP_PENSION_ACCOUNT.fullmatch(account_number) is not None


def generate_slp_lines(base_sek: Number) -> list[dict[str, Any]]:
  """The self-balancing SLP pair for a pension-premium base (SEK):

    Debit  7533 Särskild löneskatt för pensionskostnader     [base x 24.26 %]
    Credit 2514 Beräknad särskild löneskatt pensionskostnader [same amount]

  The pair nets to zero, so it never moves the payable (2440). [] for a non-positive base or when rounding gives 0.
  """
  base = to_double(base_sek)
  if base <= 0:
    return []
  amount = round_ore_double(base * SLP_RATE)
  if amount <= 0:
    return []
  desc = "Särskild löneskatt på pensionskostnader (24,26 %)"
  booked = from_double(amount)
  return [
    {"account_number": "7533", "debit_amount": booked, "credit_amount": Decimal(0), "line_description": desc},
    {"account_number": "2514", "debit_amount": Decimal(0), "credit_amount": booked, "line_description": desc},
  ]
