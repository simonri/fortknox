"""Default interim (balance) account per P&L account for a periodisering (port of
src/lib/bookkeeping/accruals/account-suggestions.ts, bookkeeping.api.02).

Förutbetalda kostnader sit on 17xx interimsfordringar, the specific account following BAS convention by cost type.
Upplupna kostnader (a cost for months before the invoice month) sit on 29xx interimsskulder, by default 2990.
Förutbetalda intäkter sit on 2970 (29xx interimsskulder); upplupna intäkter (revenue for months before the invoice
month) on 17xx interimsfordringar, by default 1790. These are suggestions the user can override; the DB CHECK only
enforces the 17xx/29xx range. accrualValueAfterEdit is the form's, in the web copy only.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal

from api.common.invariants.iso_date import is_iso_date_shaped

type AccrualDirection = Literal["expense", "revenue"]

DEFAULT_PREPAID_EXPENSE_ACCOUNT = "1790"  # Övriga förutbetalda kostnader och upplupna intäkter
DEFAULT_DEFERRED_REVENUE_ACCOUNT = "2970"  # Förutbetalda intäkter
DEFAULT_ACCRUED_EXPENSE_ACCOUNT = "2990"  # Övriga upplupna kostnader
# BAS 1790 serves both kinds of interimsfordran.
DEFAULT_ACCRUED_REVENUE_ACCOUNT = DEFAULT_PREPAID_EXPENSE_ACCOUNT

_RECEIVABLE_RANGE = re.compile(r"17[0-9]{2}")
_LIABILITY_RANGE = re.compile(r"29[0-9]{2}")
_INTERIM_RANGE = re.compile(r"(17|29)[0-9]{2}")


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


def is_valid_balance_account(_direction: AccrualDirection, account: str) -> bool:
  """The DB CHECK mirror: 17xx or 29xx in both directions. For a cost 17xx is förutbetald and 29xx upplupen; for
  revenue 29xx is förutbetald and 17xx upplupen."""
  return _INTERIM_RANGE.fullmatch(account) is not None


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


def is_accrued_cost_account(account: str | None) -> bool:
  """An upplupen kostnad: a 29xx interimsskuld."""
  return isinstance(account, str) and _LIABILITY_RANGE.fullmatch(account) is not None


def is_accrued_income_account(account: str | None) -> bool:
  """An upplupen intäkt: a 17xx interimsfordran."""
  return isinstance(account, str) and _RECEIVABLE_RANGE.fullmatch(account) is not None


def is_interim_balance_account(account: str | None) -> bool:
  """Any interim account a periodisering can use, 17xx or 29xx."""
  return is_accrued_cost_account(account) or is_accrued_income_account(account)


def is_accrued_balance_account(direction: AccrualDirection, account: str | None) -> bool:
  return is_accrued_cost_account(account) if direction == "expense" else is_accrued_income_account(account)


def period_ends_before_invoice_month(period_end: str, invoice_date: str) -> bool:
  """The period ended in a month before the invoice's (ISO strings compare as dates)."""
  return period_end < f"{invoice_date[0:7]}-01"


def suggest_expense_balance_account(target_account: str, period_end: str | None, invoice_date: str | None) -> str:
  if is_iso_date_shaped(period_end) and is_iso_date_shaped(invoice_date) and period_ends_before_invoice_month(period_end, invoice_date):  # type: ignore[arg-type]
    return "2960" if target_account.startswith("84") else DEFAULT_ACCRUED_EXPENSE_ACCOUNT
  return suggest_balance_account("expense", target_account)


def suggest_revenue_balance_account(period_end: str | None, invoice_date: str | None) -> str:
  if is_iso_date_shaped(period_end) and is_iso_date_shaped(invoice_date) and period_ends_before_invoice_month(period_end, invoice_date):  # type: ignore[arg-type]
    return DEFAULT_ACCRUED_REVENUE_ACCOUNT
  return DEFAULT_DEFERRED_REVENUE_ACCOUNT


def past_period_deferral_suggestion(
  direction: AccrualDirection, target_account: str | None, balance_account: str | None, period_end: str | None, invoice_date: str | None
) -> str | None:
  """The upplupen account a line should take instead of a förutbetald one, when its period ended before the
  invoice month; None when it already has an upplupen account or the period reaches the invoice month."""
  if not is_iso_date_shaped(period_end) or not is_iso_date_shaped(invoice_date):
    return None
  if not period_ends_before_invoice_month(period_end, invoice_date):  # type: ignore[arg-type]
    return None
  if is_accrued_balance_account(direction, balance_account):
    return None
  if direction == "revenue":
    return suggest_revenue_balance_account(period_end, invoice_date)
  return suggest_expense_balance_account(target_account or "", period_end, invoice_date)
