"""Which side a signed amount lands on (port of lib/bookkeeping/line-side.ts, ported early by bookkeeping.api.01).

A journal line carries one non-negative side. A producer holding a signed amount picks the side from its sign
instead of writing a negative debit or credit (lib/bookkeeping/engine.ts assertLinesWellFormed refuses those).
"""

from decimal import Decimal
from typing import TypedDict

from api.money import Number, js_round2


class LineSides(TypedDict):
  debit_amount: Decimal
  credit_amount: Decimal


def debit_natural(amount: Number) -> LineSides:
  """A debit-natural amount: positive on the debit side, negative flipped to the credit side (öre-rounded first)."""
  rounded = js_round2(amount)
  if rounded < 0:
    return {"debit_amount": Decimal(0), "credit_amount": -rounded}
  return {"debit_amount": rounded, "credit_amount": Decimal(0)}


def credit_natural(amount: Number) -> LineSides:
  """A credit-natural amount: positive on the credit side, negative flipped to the debit side (öre-rounded first)."""
  rounded = js_round2(amount)
  if rounded < 0:
    return {"debit_amount": -rounded, "credit_amount": Decimal(0)}
  return {"debit_amount": Decimal(0), "credit_amount": rounded}
