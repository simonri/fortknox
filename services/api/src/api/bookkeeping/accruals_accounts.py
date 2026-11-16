"""Default interim (balance) account per P&L account for a periodisering (port of
src/lib/bookkeeping/accruals/account-suggestions.ts, bookkeeping.api.02).

Förutbetalda kostnader sit on 17xx interimsfordringar, the specific account following BAS convention by cost type;
förutbetalda intäkter sit on 2970 (29xx interimsskulder). These are suggestions the user can override; the DB CHECK
only enforces the 17xx/29xx range.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal

type AccrualDirection = Literal["expense", "revenue"]

DEFAULT_PREPAID_EXPENSE_ACCOUNT = "1790"  # Övriga förutbetalda kostnader och upplupna intäkter
DEFAULT_DEFERRED_REVENUE_ACCOUNT = "2970"  # Förutbetalda intäkter

_EXPENSE_RANGE = re.compile(r"17[0-9]{2}")
_REVENUE_RANGE = re.compile(r"29[0-9]{2}")


def suggest_balance_account(direction: AccrualDirection, target_account: str) -> str:
  """The interim account for a deferred line booked to `target_account`."""
  if direction == "revenue":
    return DEFAULT_DEFERRED_REVENUE_ACCOUNT
  # Hyror (lokalkostnader 50xx) -> 1710 Förutbetalda hyreskostnader
  if target_account.startswith("50"):
    return "1710"
  # Hyra/leasing av anläggningstillgångar (52xx) and leasing personbilar (5615) -> 1720 Förutbetalda leasingavgifter
  if target_account.startswith("52") or target_account == "5615":
    return "1720"
  # Försäkringar (63xx) -> 1730 Förutbetalda försäkringspremier
  if target_account.startswith("63"):
    return "1730"
  # Räntekostnader (84xx) -> 1740 Förutbetalda räntekostnader
  if target_account.startswith("84"):
    return "1740"
  return DEFAULT_PREPAID_EXPENSE_ACCOUNT


def is_valid_balance_account(direction: AccrualDirection, account: str) -> bool:
  """The DB CHECK mirror: 17xx for expense schedules, 29xx for revenue schedules."""
  return (_EXPENSE_RANGE if direction == "expense" else _REVENUE_RANGE).fullmatch(account) is not None


def item_has_accrual(item: Mapping[str, Any]) -> bool:
  """True when the line carries a complete periodisering period."""
  return bool(item.get("accrual_period_start") and item.get("accrual_period_end"))


def resolve_booking_account(direction: AccrualDirection, item: Mapping[str, Any], pl_account: str) -> str:
  """The account a line's net amount is booked to: the interim account for a deferred line, otherwise the line's own
  P&L account (the entry generators keep VAT/AP/AR lines untouched while the net moves to 17xx/29xx)."""
  if not item_has_accrual(item):
    return pl_account
  account = item.get("accrual_balance_account")  # `??`: an empty string is kept
  return account if account is not None else suggest_balance_account(direction, pl_account)
