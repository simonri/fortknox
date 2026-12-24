"""Which cash account a bank FILE belongs to (crm#1204; port of src/lib/cash-accounts/file-account.ts).

A bank file names its own account (`{iban, clearing, account_number}`, BankFileAccountIdentity). The import used to drop
that and bind the rows to whatever ledger the user picked from the chart: a chart imported from SIE names 1930 after the
bank account ("Företagskonto 8105-..."), so a statement of the account already synced on 1931 landed on 1930. The dedup
account guard (same_cash_account) then saw two accounts, rightly, and every row the bank feed already held came in again.

The fix is to put the file on the cash account that already IS its bank account, so the existing guard compares like with
like; not a second, IBAN-keyed duplicate check beside it. This module is the one rule for "this file is that cash
account":
  - both sides carry an IBAN: equal IBANs, nothing else;
  - otherwise the Swedish domestic number: the 17-digit account part of a Swedish IBAN, the BBAN a bank feed stores, or
    the clearing and account number typed in for invoices, against the clearing and account number the file prints.
A match must account for every digit the file prints, in order, with only zero padding between them (banks pad
differently), so two different accounts never match. A bank the rule cannot read simply does not match, and the import
works as before.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.cash_accounts.ledger_slots import normalize_iban


class FileAccountMatch(TypedDict):
  """`ledger_account` is where the import settles: the bank-fed, enabled row first when several match.
  `ledger_accounts` is every ledger whose cash account is the file's bank account (twins after a reconnect)."""

  ledger_account: str
  ledger_accounts: list[str]


_MIN_ACCOUNT_DIGITS = 7
"""Fewest digits an account number alone must carry to stand for an account."""

_NOT_DIGIT = re.compile(r"[^0-9]")
_SWEDISH_IBAN = re.compile(r"SE[0-9]{22}")


def _digits(value: str | None) -> str:
  return _NOT_DIGIT.sub("", value or "")


def _swedish_account_part(iban: str | None) -> str | None:
  """The 17-digit account part of a Swedish IBAN (SEkk + bank code + 17), else None."""
  return iban[7:] if iban and _SWEDISH_IBAN.fullmatch(iban) else None


def _printed_matches_domestic(clearing_printed: str | None, account_printed: str | None, domestic: str) -> bool:
  """Whether a printed (clearing, account number) pair is the domestic number `domestic`. Each reading must use every
  printed digit: clearing then account with zero padding around them, or the account number alone (some banks keep the
  clearing number out of the IBAN). When no clearing column exists, the first four (or, for Swedbank's 8xxx-x, five)
  printed digits are tried as the clearing number."""
  account = _digits(account_printed)
  if not account or not domestic:
    return False
  clearing = _digits(clearing_printed)
  readings = [(clearing, account)] if clearing else [("", account), (account[:4], account[4:]), (account[:5], account[5:])]
  for c, a in readings:
    rest = a.lstrip("0")
    if not rest:
      continue
    if c:
      # A Swedbank clearing printed without its fifth (check) digit.
      check_digit = "[0-9]?" if len(c) == 4 and c.startswith("8") else ""
      if re.fullmatch(f"0*{c}{check_digit}0*{rest}", domestic):
        return True
    if len(rest) >= _MIN_ACCOUNT_DIGITS and re.fullmatch(f"0*{rest}", domestic):
      return True
  return False


def _domestic_numbers_of(row: Mapping[str, Any]) -> list[str]:
  """The domestic numbers a cash account is known by."""
  numbers: list[str] = []
  iban_part = _swedish_account_part(normalize_iban(row["iban"]))
  if iban_part:
    numbers.append(iban_part)
  bban = _digits(row["bban"])
  if len(bban) >= _MIN_ACCOUNT_DIGITS:
    numbers.append(bban)
  account_number = _digits(row["account_number"])
  typed = _digits(row["clearing_number"]) + account_number
  if account_number and len(typed) >= _MIN_ACCOUNT_DIGITS:
    numbers.append(typed)
  return numbers


def is_file_account(identity: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
  """Whether the file's identity is this cash account's bank account."""
  file_iban = normalize_iban(identity["iban"])
  row_iban = normalize_iban(row["iban"])
  if file_iban and row_iban:
    return file_iban == row_iban
  clearing, account = (None, _swedish_account_part(file_iban)) if file_iban else (identity["clearing"], identity["account_number"])
  if not account:
    return False
  return any(_printed_matches_domestic(clearing, account, domestic) for domestic in _domestic_numbers_of(row))


def _preference(row: Mapping[str, Any]) -> int:
  """Bank-fed enabled rows first, then enabled, then primary, then by ledger."""
  held = 0 if row["enabled"] and row["bank_connection_id"] else 2 if row["enabled"] else 4
  return held + (0 if row["is_primary"] else 1)


def match_file_account(identity: Mapping[str, Any] | None, rows: Sequence[Mapping[str, Any]], currency: str | None = None) -> FileAccountMatch | None:
  """The cash account(s) a file belongs to, or None when none is its bank account. `currency` (the file's) keeps a
  multi-currency account's other pockets out: they share the IBAN but are other cash accounts."""
  if not identity:
    return None
  wanted = currency.upper() if currency else None
  matches = sorted(
    (row for row in rows if (not wanted or not row["currency"] or row["currency"].upper() == wanted) and is_file_account(identity, row)),
    key=lambda row: (_preference(row), row["ledger_account"]),
  )
  if not matches:
    return None
  return {"ledger_account": matches[0]["ledger_account"], "ledger_accounts": list(dict.fromkeys(row["ledger_account"] for row in matches))}


def file_account_label(identity: Mapping[str, Any]) -> str:
  """The file's account as the bank prints it, for the wizard."""
  if identity["iban"]:
    return re.sub(r"(.{4})(?=.)", r"\1 ", identity["iban"])
  return ", ".join(part for part in (identity["clearing"], identity["account_number"]) if part)


async def load_file_account_match(
  session: AsyncSession, company_id: UUID | str, identity: Mapping[str, Any] | None, currency: str | None = None
) -> FileAccountMatch | None:
  """Read the company's cash accounts and match the file to them. Raises on a failed read: the caller decides whether the
  match is advisory (the parse preview) or a guard (execute)."""
  if not identity:
    return None
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("""SELECT ledger_account, iban, bban, clearing_number, account_number, currency, enabled, is_primary, bank_connection_id
                  FROM cash_accounts WHERE company_id = :c"""),
        {"c": company_id},
      )
      rows = [dict(row) for row in result.mappings()]
  except DBAPIError as error:
    raise RuntimeError(f"cash account lookup failed: {pg_error_message(error)}") from error
  return match_file_account(identity, rows, currency)
