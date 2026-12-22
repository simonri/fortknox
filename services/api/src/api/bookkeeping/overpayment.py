"""A customer overpayment on a bank-matched SEK invoice (port of lib/bookkeeping/overpayment.ts, ported early by
bookkeeping.delta.21).

The part of the bank receipt above what the invoice still owed, by a krona or more. Anything under a krona is
öresavrundning and settles on 3740 automatically (ore_rounding.py); this is the band above it, never booked without
the user naming the account (crm#253).

  2420 Förskott från kunder: the customer's money, a liability to refund or to offset against a later invoice. Any
       amount.
  3740 Öres- och kronutjämning: the customer rounded the payment up. FAR Redovisa rätt (Fakturaförsäljning): when the
       customer has rounded to whole kronor the difference may be booked separately on 3740. Only under
       OVERPAYMENT_ROUNDING_MAX, so a real overpayment is never written off as rounding. No VAT, like the öre line.

The invoice settles for exactly what it owed; the bank leg books what arrived and the chosen account takes the excess,
so 1930 follows the bank statement and 1510 (or the kontantmetoden revenue) never moves.
"""

from decimal import Decimal
from typing import Any

from api.money import ORE_ROUNDING_ACCOUNT, ORE_ROUNDING_SETTLEMENT_MAX, Number, from_double, round_ore_double, to_double

# BAS 2420 Förskott från kunder.
CUSTOMER_ADVANCE_ACCOUNT = "2420"

# The accounts a customer overpayment may be booked on.
OVERPAYMENT_ACCOUNTS: tuple[str, ...] = (CUSTOMER_ADVANCE_ACCOUNT, ORE_ROUNDING_ACCOUNT)

# 3740 takes an overpayment strictly under this (SEK): a customer rounding up to the next ten kronor stays inside it, a
# real overpayment does not. 2420 has no cap.
OVERPAYMENT_ROUNDING_MAX = 10


def is_overpayment_account(value: Any) -> bool:
  return isinstance(value, str) and value in OVERPAYMENT_ACCOUNTS


def overpayment_excess(owed_sek: Number, bank_sek: Number) -> Decimal:
  """round_ore(bank - owed) when the bank moved a krona or more above what was owed, else 0 (an exact or short
  settlement, or an öre residual that ore_rounding.py books)."""
  excess = round_ore_double(round_ore_double(to_double(bank_sek)) - round_ore_double(to_double(owed_sek)))
  return from_double(excess) if excess >= float(ORE_ROUNDING_SETTLEMENT_MAX) else Decimal(0)


def overpayment_allowed(account: str, excess: Number) -> bool:
  """Whether `account` may take `excess` (3740 only under the cap)."""
  if not is_overpayment_account(account):
    return False
  return account != ORE_ROUNDING_ACCOUNT or excess < OVERPAYMENT_ROUNDING_MAX


def overpayment_line(excess: Decimal, account: str) -> dict[str, Any]:
  """The credit line for a non-zero overpayment_excess on the chosen account."""
  return {
    "account_number": account,
    "debit_amount": Decimal(0),
    "credit_amount": excess,
    "line_description": "Kronutjämning" if account == ORE_ROUNDING_ACCOUNT else "Överbetalning, förskott från kund",
  }
