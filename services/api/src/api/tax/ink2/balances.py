"""Amounts out of trial balance rows, shared by the INK2 computations."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.money import from_double, to_double, truncate_to_whole_kronor

HALF_ORE = Decimal("0.005")


def amount_of(value: Any) -> Decimal:
  """`Number(value) || 0` as a Decimal."""
  if value is None:
    return Decimal(0)
  amount = value if isinstance(value, Decimal) else from_double(to_double(value))
  return amount if amount.is_finite() else Decimal(0)


def closing_net_debit(row: Mapping[str, Any]) -> Decimal:
  """UB, debit-positive."""
  return amount_of(row["closing_debit"]) - amount_of(row["closing_credit"])


def opening_net_credit(row: Mapping[str, Any]) -> Decimal:
  """IB, credit-positive."""
  return amount_of(row["opening_credit"]) - amount_of(row["opening_debit"])


def whole_kronor(amount: Decimal) -> int:
  """truncateToWholeKronor as an int: öretal bortfaller."""
  return int(truncate_to_whole_kronor(amount))
