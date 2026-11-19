"""Which 19xx account a bank account books on, which existing row it may take over, and what a new chart row for it
is called (port of src/lib/cash-accounts/ledger-slots.ts, ported early by banking.api.01).

One rule for the server allocation (find_free_ledger_account and the chart writers in api.cash_accounts) and the
onboarding preview, which sends its choice as an explicit mapping. Pure.
"""

import re
from collections.abc import Iterable
from typing import TypedDict

# Suggested BAS account per currency.
CURRENCY_LEDGER_DEFAULTS: dict[str, str] = {
  "SEK": "1930",
  "EUR": "1932",
  "USD": "1933",
  "GBP": "1934",
}

_RESERVED = frozenset(CURRENCY_LEDGER_DEFAULTS.values())
# JS `\s`: whitespace plus the line terminators and the Unicode space separators.
_JS_WS = re.compile(r"[\s   -     　﻿]+")


def default_ledger_for_currency(currency: str) -> str:
  return CURRENCY_LEDGER_DEFAULTS.get(currency.upper(), "1930")


def normalize_iban(iban: str | None) -> str | None:
  """Normalize an IBAN for comparison: ASPSPs format the same account both as "SE45 5000 0000 0583 9825 7466" and
  "SE4550000000058398257466"."""
  if not iban:
    return None
  normalized = _JS_WS.sub("", iban).upper()
  return normalized or None


class SlotHolder(TypedDict):
  """A cash_accounts row that already holds a 19xx slot. `live`: a live bank connection syncs onto the row."""

  ledger_account: str
  iban: str | None
  currency: str
  live: bool


def holder_adoptable_by(holder: dict[str, object], want: dict[str, object]) -> bool:
  """Whether a bank account (`want`: {iban?, currency}) may take over the slot `holder` ({iban, currency, live}) sits
  on, promoting that row in place: never a live claim, same currency (the stored one against the upper-cased input),
  and no IBAN on the holder or the same one. An account with no IBAN can only take over a holder with none either."""
  if holder.get("live"):
    return False
  if holder.get("currency") != str(want["currency"]).upper():
    return False
  held = normalize_iban(holder.get("iban"))  # type: ignore[arg-type]
  return held is None or held == normalize_iban(want.get("iban"))  # type: ignore[arg-type]


def overflow_ledger_slots(taken: Iterable[str], chart: Iterable[str] = ()) -> list[str]:
  """The overflow slots in the order they are handed out: the free-use 1931 to 1959 sub-accounts, never a currency
  default and never one in `taken`. Numbers the chart does not have yet come first; the chart-occupied ones follow."""
  skip = set(taken)
  named = set(chart)
  fresh: list[str] = []
  occupied: list[str] = []
  for n in range(1931, 1960):
    slot = str(n)
    if slot in _RESERVED or slot in skip:
      continue
    if slot in named:
      occupied.append(slot)
    else:
      fresh.append(slot)
  return [*fresh, *occupied]


def bank_ledger_name(currency: str) -> str:
  """Chart name for a bank account's new free-use 19xx account: its currency, never the number's."""
  return f"Bankkonto {currency.upper()}"
