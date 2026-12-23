"""Which side a signed amount lands on (port of lib/bookkeeping/line-side.ts, ported early by bookkeeping.api.01;
amountInCurrencyToStore and buildStornoLines at f55bc8614 ported early by bookkeeping.delta.20, whose engine reads them).

A journal line carries one non-negative side. A producer holding a signed amount picks the side from its sign
instead of writing a negative debit or credit (lib/bookkeeping/engine.ts assertLinesWellFormed refuses those).
"""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from api.currency.currency_utils import is_kronor_currency
from api.money import Number, from_double, round_ore, to_double


class LineSides(TypedDict):
  debit_amount: Decimal
  credit_amount: Decimal


def debit_natural(amount: Number) -> LineSides:
  """A debit-natural amount: positive on the debit side, negative flipped to the credit side (öre-rounded first)."""
  rounded = round_ore(amount)
  if rounded < 0:
    return {"debit_amount": Decimal(0), "credit_amount": -rounded}
  return {"debit_amount": rounded, "credit_amount": Decimal(0)}


def credit_natural(amount: Number) -> LineSides:
  """A credit-natural amount: positive on the credit side, negative flipped to the debit side (öre-rounded first)."""
  rounded = round_ore(amount)
  if rounded < 0:
    return {"debit_amount": -rounded, "credit_amount": Decimal(0)}
  return {"debit_amount": Decimal(0), "credit_amount": rounded}


def amount_in_currency_to_store(currency: str | None, amount: Number | None) -> float | None:
  """The amount_in_currency a line keeps: none for an absent or unreadable amount; a kronor line's 0 is no foreign
  figure (None), a foreign line's 0 is one and stays 0. `Number(amount)` of a string reads it whole."""
  if amount is None or amount == "":
    return None
  try:
    value = to_double(amount.strip() or "0") if isinstance(amount, str) else to_double(amount)
  except (ArithmeticError, ValueError):
    return None
  if not math.isfinite(value):
    return None
  if value != 0:
    return value
  return None if is_kronor_currency(currency.strip() if currency is not None else None) else 0.0


def build_storno_lines(lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The storno of each posted line: the same amount on the opposite side, for reverse_entry and correct_entry alike.
  The swap runs on the line's NET (credit_natural of debit minus credit), so a legacy negative-side line reverses to
  a well-formed positive line on the opposite side; amount_in_currency is negated (a kept 0 stays 0, not -0)."""
  out = []
  for line in lines:
    foreign = amount_in_currency_to_store(line.get("currency"), line.get("amount_in_currency"))
    net = js_number_or_zero(line.get("debit_amount")) - js_number_or_zero(line.get("credit_amount"))
    out.append({"line": line, **credit_natural(from_double(net)), "amount_in_currency": None if foreign is None else 0 - foreign})
  return out


def js_number_or_zero(value: Any) -> float:
  """`Number(value) || 0`."""
  if value is None:
    return 0.0
  try:
    number = to_double(value.strip() or "0") if isinstance(value, str) else to_double(value)
  except (ArithmeticError, ValueError):
    return 0.0
  return 0.0 if math.isnan(number) else number
