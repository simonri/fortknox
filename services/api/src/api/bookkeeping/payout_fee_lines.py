"""A payment service's fee rows on a batch match (lib/bookkeeping/payout-fee-lines.ts, bookkeeping.api.15).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv). The rules run inside the request schema, on the doubles Zod compared.
"""

from collections.abc import Iterable
from typing import Any

from api.bookkeeping.payment_fee import PAYMENT_FEE_ACCOUNT
from api.common.zod import compile_js_regex
from api.money import round_ore_double

MAX_PAYOUT_FEES = 5
PAYOUT_FEE_DESCRIPTION_MAX = 100

_PAYOUT_FEE_CLASS = PAYMENT_FEE_ACCOUNT[0:1]
_FOUR_DIGITS = compile_js_regex(r"^\d{4}$")


def is_payout_fee_account(account: Any) -> bool:
  """A BAS account in the class of the payment_fees role (class 6)."""
  return isinstance(account, str) and _FOUR_DIGITS.search(account) is not None and account[0] == _PAYOUT_FEE_CLASS


def payout_fee_total(fees: Iterable[Any] | None) -> float:
  """sumOre of the öre-rounded fee amounts, as a double."""
  total = 0.0
  for fee in fees or ():
    amount = fee["amount"] if isinstance(fee, dict) else fee.amount
    total += round_ore_double(float(amount))
  return round_ore_double(total)


def payout_fees_within_invoices(allocated_total: float, fee_total: float) -> bool:
  return round_ore_double(fee_total) < round_ore_double(allocated_total)
