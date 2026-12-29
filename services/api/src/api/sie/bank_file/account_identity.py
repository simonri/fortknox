"""The statement's own bank account, read from the file (crm#1204; port of src/lib/import/bank-file/account-identity.ts).

The parsers call these helpers; which cash account an identity IS gets decided in one place, match_file_account
(api.cash_accounts.file_account). Nothing here guesses: a file that names no account, or names more than one, has no
identity, and the import then works as before.
"""

import re
from collections.abc import Iterable, Sequence

from api.cash_accounts.ledger_slots import normalize_iban
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.sie.bank_file.types import BankFileAccountIdentity

_MIN_ACCOUNT_DIGITS = 7
"""Fewest digits (clearing included) a printed number must carry to name an account."""

_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{8,30}")
_IBAN_SHAPED = re.compile(r"[A-Za-z]{2}[0-9]{2}")
_NOT_DIGIT = re.compile(r"[^0-9]")


def _digits(value: str | None) -> str:
  return _NOT_DIGIT.sub("", value or "")


def account_identity(iban: str | None = None, clearing: str | None = None, account_number: str | None = None) -> BankFileAccountIdentity | None:
  """accountIdentity: an identity from what a file printed, or None when the parts name nothing: an IBAN that is not
  one, or a number too short to be an account number. A printed value shaped like an IBAN is read as the IBAN."""
  printed = js_trim(account_number or "") or None
  printed_iban = normalize_iban(printed) if printed and _IBAN_SHAPED.match(printed) else None
  candidate = normalize_iban(iban) or printed_iban
  valid_iban = candidate if candidate and _IBAN.fullmatch(candidate) else None

  printed_clearing = js_trim(clearing or "") or None
  number = None if printed_iban else printed
  has_number = number is not None and len(_digits(printed_clearing)) + len(_digits(number)) >= _MIN_ACCOUNT_DIGITS

  if not valid_iban and not has_number:
    return None
  return {"iban": valid_iban, "clearing": printed_clearing if has_number else None, "account_number": number if has_number else None}


def _identity_key(identity: BankFileAccountIdentity) -> str:
  return identity["iban"] or f"{_digits(identity['clearing'])}|{_digits(identity['account_number'])}"


def shared_account_identity(identities: Iterable[BankFileAccountIdentity | None]) -> BankFileAccountIdentity | None:
  """sharedAccountIdentity: the one account every part of a file names (each row of a Swedbank export, each <Stmt> of a
  camt.053 file). None as soon as one part names none or a different one: rows of two accounts have no single home."""
  shared: BankFileAccountIdentity | None = None
  for identity in identities:
    if identity is None:
      return None
    if shared is not None and _identity_key(shared) != _identity_key(identity):
      return None
    shared = shared or identity
  return shared


_PREAMBLE_ACCOUNT = js_re(r"^\s*\"?konto(?:nummer|nr)\"?\s*[:;,]\s*\"?([^\";,]*\d[^\";,]*)", "i")
"""'Kontonummer;6789 123 456 789' (Handelsbanken), 'Kontonummer: 1234 567 890' (ICA Banken), 'Kontonummer,9750-8770139'
(Northmill): the account line some exports print above the column header."""


def preamble_account_identity(lines: Sequence[str], header_idx: int) -> BankFileAccountIdentity | None:
  """preambleAccountIdentity: the account named in the lines above the column header, if any."""
  for line in lines[: max(header_idx, 0)]:
    match = _PREAMBLE_ACCOUNT.match(line)
    if match:
      return account_identity(account_number=match.group(1))
  return None
