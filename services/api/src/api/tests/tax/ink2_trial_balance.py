"""Trial balance rows for the INK2 rule tests."""

from decimal import Decimal
from typing import Any


def money(value: float | str) -> Decimal:
  return Decimal(str(value))


def trial_balance_row(account_number: str, opening: Decimal = Decimal(0), closing: Decimal = Decimal(0)) -> dict[str, Any]:
  """A row from credit-positive opening and closing balances."""
  change = closing - opening
  zero = Decimal(0)
  return {
    "account_number": account_number,
    "account_name": f"Konto {account_number}",
    "account_class": int(account_number[0]),
    "opening_debit": max(zero, -opening),
    "opening_credit": max(zero, opening),
    "period_debit": max(zero, -change),
    "period_credit": max(zero, change),
    "closing_debit": max(zero, -closing),
    "closing_credit": max(zero, closing),
  }
