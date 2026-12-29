"""What an SIE file's year opens on, and how its verifikat are named (formatVoucherRef, the opening balance wording,
isBalanceSheetAccount, getEffectiveOpeningBalances and getEffectiveObjectOpeningBalances of src/lib/import/sie-parser.ts;
the rest of that file is import_export.api.11's).

A parsed file is the ParsedSIEFile as a dict under its TS keys, a verifikat's `date` as a date."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Final, Literal

from api.common.js_error import js_trim

OPENING_BALANCE_DESCRIPTION: Final = re.compile(r"ing[åa]ende balans|ing[åa]ende saldo|opening balance", re.IGNORECASE)
SHARE_CAPITAL_DESCRIPTION: Final = re.compile(r"aktiekapital", re.IGNORECASE)
"""A deposit of share capital on the year's first day is a real bank movement, never an opening balance."""

type ObjectOpeningBalanceSource = Literal["oib", "prior_year_oub", "none"]


@dataclass(frozen=True, slots=True)
class EffectiveObjectOpeningBalances:
  rows: list[dict[str, Any]]
  source: ObjectOpeningBalanceSource


def format_voucher_ref(voucher: Mapping[str, Any], ordinal: int) -> str:
  """formatVoucherRef: how a verifikat is found in the source file, unique within it. "A12"; a SIE4I verifikat without a
  number takes its position among the file's #VER records (`ordinal`, from 1): "A#3", or "#3" without a series. A repeated
  number names its source verifikat and stays unique: "A762#909"."""
  series = js_trim(voucher["series"])
  if voucher.get("numberOmitted"):
    return f"{series}#{ordinal}"
  return f"{series}{voucher['number']}#{ordinal}" if voucher.get("numberRepeated") else f"{series}{voucher['number']}"


def is_balance_sheet_account(account_number: str) -> bool:
  """Class 1-2, by the first digit."""
  return account_number.startswith(("1", "2"))


def reads_as_opening_balance(day: date, year_start: str | None, accounts: list[str], description: str | None) -> bool:
  """Whether a verifikat is the year's ingående balans written as an ordinary #VER: on the year's first day, only balance
  sheet accounts, the wording, and no share capital. The parser asks it of the source accounts and the import of the mapped
  ones, so the two checks cannot drift apart. A missed one can still be marked by hand in Bankavstämning."""
  return (
    bool(year_start)
    and year_start[:10] == day.isoformat()
    and bool(accounts)
    and all(map(is_balance_sheet_account, accounts))
    and OPENING_BALANCE_DESCRIPTION.search(description or "") is not None
    and SHARE_CAPITAL_DESCRIPTION.search(description or "") is None
  )


def has_opening_balance_voucher_candidate(parsed: Mapping[str, Any]) -> bool:
  """hasOpeningBalanceVoucherCandidate: on the source accounts, so a candidate the import later skips as unmapped still
  counts here, and no opening balance is then booked at all."""
  start = parsed["stats"].get("fiscalYearStart")
  return bool(start) and any(
    reads_as_opening_balance(voucher["date"], start, [line["account"] for line in voucher["lines"]], voucher.get("description"))
    for voucher in parsed["vouchers"]
  )


def get_effective_opening_balances(parsed: Mapping[str, Any]) -> dict[str, Any]:
  """getEffectiveOpeningBalances (issue #675): the opening balances the import books, `{balances, derivedFromPriorYearUB}`.
  The file's own #IB 0 as they are; else none when a verifikat stands in for them (deriving them too would count every
  balance sheet account twice); else last year's #UB of the balance sheet accounts, since a result account opens at zero."""
  explicit = [balance for balance in parsed["openingBalances"] if balance["yearIndex"] == 0]
  if explicit:
    return {"balances": explicit, "derivedFromPriorYearUB": False}
  if has_opening_balance_voucher_candidate(parsed):
    return {"balances": [], "derivedFromPriorYearUB": False}
  derived = _prior_year_closing(parsed["closingBalances"])
  return {"balances": derived, "derivedFromPriorYearUB": bool(derived)}


def _prior_year_closing(balances: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{**balance, "yearIndex": 0} for balance in balances if balance["yearIndex"] == -1 and is_balance_sheet_account(balance["account"])]


def select_object_opening_balances(parsed: Mapping[str, Any], source: ObjectOpeningBalanceSource) -> list[dict[str, Any]]:
  """selectObjectOpeningBalances: the object rows of a source already resolved. The job seals the source when it reads the
  whole file and picks the rows later."""
  if source == "oib":
    return [balance for balance in parsed.get("objectOpeningBalances") or [] if balance["yearIndex"] == 0]
  return _prior_year_closing(parsed.get("objectClosingBalances") or []) if source == "prior_year_oub" else []


def get_effective_object_opening_balances(parsed: Mapping[str, Any]) -> EffectiveObjectOpeningBalances:
  """getEffectiveObjectOpeningBalances (issue #3313): the #OIB/#OUB rows that belong to the effective opening balances. None
  when a verifikat stands in for them: its lines carry their own objects."""
  effective = get_effective_opening_balances(parsed)
  source: ObjectOpeningBalanceSource = "none" if not effective["balances"] else "prior_year_oub" if effective["derivedFromPriorYearUB"] else "oib"
  return EffectiveObjectOpeningBalances(select_object_opening_balances(parsed, source), source)
