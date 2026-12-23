"""The ISO 20022 pain.001 value rules both payment files write (port of src/lib/payments/pain001-format.ts), the salary file
and the supplier file.

Amounts are rendered to öre with roundOre, and a control sum adds the amounts AS RENDERED: CtrlSum must equal the sum of the
InstdAmt values or the bank refuses the file, so summing the raw values and rounding once can differ by an öre.
"""

from collections.abc import Iterable

from api.common.js_error import js_slice
from api.money import Number, round_ore_double, to_double
from api.transactions.payments._js import ore_fixed


def format_pain_amount(amount: Number) -> str:
  """An amount as pain.001 writes it: two decimals, dot separator."""
  return ore_fixed(amount)


def pain_control_sum(amounts: Iterable[Number]) -> float:
  """The control sum of the amounts as rendered (each rounded to öre first)."""
  total = 0.0
  for amount in amounts:
    total = round_ore_double(total + round_ore_double(to_double(amount)))
  return total


def max35(value: str) -> str:
  """Truncate to Max35Text."""
  return js_slice(value, 35)


def suffix_id(base: str, suffix: str) -> str:
  """Append a suffix to a base id, truncating the BASE so the result stays Max35Text: the suffix carries the uniqueness (a
  per-transaction counter) and must survive intact."""
  return js_slice(base, max(1, 35 - len(suffix))) + suffix
