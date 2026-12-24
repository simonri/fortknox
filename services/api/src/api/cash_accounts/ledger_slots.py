"""Which 19xx account a bank account books on, which existing row it may take over, and what a new chart row for it
is called (port of src/lib/cash-accounts/ledger-slots.ts, ported early by banking.api.01).

One rule for the server allocation (find_free_ledger_account and the chart writers in api.cash_accounts) and the
onboarding preview, which sends its choice as an explicit mapping. Pure.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, TypedDict

from api.common.zod import js_trim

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


def currency_key(currency: Any) -> str:
  """A row or a bank's account without a currency is in SEK, the column default."""
  return (js_trim(str(currency)) if currency is not None else "").upper() or "SEK"


def physical_account_key(row: Mapping[str, Any]) -> str | None:
  """Identity of the physical bank account a row represents: normalized IBAN plus currency, or None for rows without an
  IBAN (manual, CSV, kassa). The one spelling of "same IBAN, same currency" for cash_accounts rows and for the accounts
  a bank reports; public.normalize_iban is the SQL side."""
  iban = normalize_iban(row.get("iban"))
  return f"{iban}|{currency_key(row.get('currency'))}" if iban else None


def same_cash_account(a: str | None, b: str | None, physical_key_by_id: Mapping[str, str]) -> bool:
  """Whether two cash_accounts row ids may be the same bank account (ingest's content-dedup guard and the booking
  guard). A None id stays compatible (legacy rows without a binding); two different ids match only when both rows carry
  an equal physical key. A row without a key never matches another id: a missing IBAN is not evidence of identity."""
  if a is None or b is None or a == b:
    return True
  key_a = physical_key_by_id.get(a)
  return key_a is not None and key_a == physical_key_by_id.get(b)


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


def _digits_of(value: str | None) -> str:
  return re.sub(r"[^0-9]", "", value or "")


def _payment_detail_runs(details: Mapping[str, Any]) -> list[str]:
  """The digit runs payment details name: clearing plus account number, and the account number alone (Handelsbanken's
  IBAN carries no clearing number). A clearing number typed into the account field as well is taken out once. Short runs
  are dropped: they would match some other account by chance."""
  clearing = _digits_of(details.get("clearing_number"))
  account = _digits_of(details.get("account_number"))
  if clearing and len(account) > len(clearing) and account.startswith(clearing):
    account = account[len(clearing) :]
  runs: list[str] = []
  if clearing and account and len(clearing) + len(account) >= 8:
    runs.append(clearing + account)
  if len(account) >= 7:
    runs.append(account)
  return runs


def payment_details_point_at(details: Mapping[str, Any], account: Mapping[str, Any]) -> bool:
  """Whether payment details ({clearing_number?, account_number?}) point at this bank account ({iban?, bban?}): one of
  their digit runs appears in the account's IBAN (after country and check digits) or BBAN. Matched anywhere, so details
  typed with a digit or two missing still find their account; the caller only acts on a match that is unique within the
  consent."""
  runs = _payment_detail_runs(details)
  if not runs:
    return False
  iban = normalize_iban(account.get("iban"))
  haystacks = [h for h in (_digits_of(iban[4:]) if iban else "", _digits_of(account.get("bban"))) if h]
  return any(run in digits for run in runs for digits in haystacks)


def _same_consent_account(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
  if a["currency"].upper() != b["currency"].upper():
    return False
  iban_a = normalize_iban(a.get("iban"))
  iban_b = normalize_iban(b.get("iban"))
  if iban_a and iban_b:
    return iban_a == iban_b
  bban_a = _digits_of(a.get("bban"))
  return bban_a != "" and bban_a == _digits_of(b.get("bban"))


def seeded_row_belongs_to_another(holder: Mapping[str, Any], want: Mapping[str, Any], consent: Sequence[Mapping[str, Any]]) -> bool:
  """Whether the seeded row ({iban, currency, clearing_number?, account_number?, payee_iban?}, no IBAN of its own)
  belongs to ANOTHER account of the same consent than `want` ({iban?, bban?, currency}): its clearing and account number,
  or when those name no account its printed IBAN, point at exactly one same-currency account in `consent`, and that is
  not `want`. Then `want` leaves the row, its ledger and the statement rows on it to that account. With no match, or more
  than one, the first account to ask takes the row as before (crm#1498). The number decides when it names an account, so
  the printed IBAN only adds a match where there was none."""
  if normalize_iban(holder.get("iban")) is not None:
    return False
  same_currency = [account for account in consent if account["currency"].upper() == holder["currency"]]
  matches = [account for account in same_currency if payment_details_point_at(holder, account)]
  if not matches:
    printed = normalize_iban(holder.get("payee_iban"))
    matches = [account for account in same_currency if printed is not None and printed == normalize_iban(account.get("iban"))]
  if len(matches) != 1:
    return False
  return not _same_consent_account(matches[0], want)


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
