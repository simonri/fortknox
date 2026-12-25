"""Swedish bank account check-digit validation ("kontrollsiffra"), per the Bankgirot document "Bankernas kontonummer /
Bank Account Numbers in Swedish Banks", dated 2024-02-22 (port of src/lib/bankgiro/account-number.ts, purchasing.api.03).

Used ONLY as a non-blocking hint: a passing check digit does not prove the account exists at the bank, and a clearing
the document does not list returns 'unknown' (no opinion) rather than a guess.

Account structure, as the document defines it:
  Type 1: 4-digit clearing + 7-digit account (check digit last), 11-modul with the weights 1, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1.
    comment 1: weighs the clearing except its first digit, and the 7 account digits (10 digits).
    comment 2: weighs the whole clearing and the 7 account digits (11 digits).
  Type 2: the clearing is not part of the account number.
    comment 1: 10-digit account, 10-modul over the last 10 digits.
    comment 2: 9-digit account, 11-modul over the 9 digits (Handelsbanken).
    comment 3: account of up to 10 digits, 10-modul over the last 10 digits "som regel" (as a rule).

Two rules here are not in the document and are kept from the earlier implementation: Forex Bank 9400-9449 as Type 1
comment 1 (anchored by a real example account in the tests), and the 10-modul check of the fifth digit of a 5-digit
Swedbank clearing (8xxx-x).
"""

import re
from dataclasses import dataclass
from typing import Literal

from api.payment_files.luhn import luhn_validate

type AccountChecksumResult = Literal["valid", "invalid", "unknown"]

# Swedish "11-modulen" weights. For an N-digit input the last N weights are used, applied left-to-right, so the
# rightmost (check) digit gets weight 1. Valid when the weighted sum is non-zero and divisible by 11.
_MOD11_WEIGHTS = (1, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1)
_NON_DIGITS = re.compile(r"[^0-9]")


def _mod11_valid(digits: str) -> bool:
  if len(digits) == 0 or len(digits) > len(_MOD11_WEIGHTS):
    return False
  weights = _MOD11_WEIGHTS[len(_MOD11_WEIGHTS) - len(digits) :]
  total = sum(int(d) * w for d, w in zip(digits, weights, strict=True))
  return total != 0 and total % 11 == 0


@dataclass(frozen=True, slots=True)
class _ClearingRule:
  type: Literal[1, 2]
  comment: Literal[1, 2, 3]


@dataclass(frozen=True, slots=True)
class _ClearingRange:
  low: int
  high: int
  type: Literal[1, 2]
  comment: Literal[1, 2, 3]


# The document's tables, Type 1 then Type 2, each range with its comment number.
_CLEARING_RANGES = (
  # Type 1, comment 1: clearing except its first digit + 7 account digits.
  _ClearingRange(1100, 1199, 1, 1),  # Nordea
  _ClearingRange(1200, 1399, 1, 1),  # Danske Bank
  _ClearingRange(1400, 2099, 1, 1),  # Nordea
  _ClearingRange(2400, 2499, 1, 1),  # Danske Bank
  _ClearingRange(3000, 3399, 1, 1),  # Nordea (except personkonto 3300)
  _ClearingRange(3400, 3409, 1, 1),  # Länsförsäkringar Bank
  _ClearingRange(3410, 3999, 1, 1),  # Nordea (except personkonto 3782)
  _ClearingRange(5000, 5999, 1, 1),  # SEB
  _ClearingRange(7000, 7999, 1, 1),  # Swedbank
  _ClearingRange(9060, 9069, 1, 1),  # Länsförsäkringar Bank
  _ClearingRange(9070, 9079, 1, 1),  # Multitude Bank
  _ClearingRange(9120, 9124, 1, 1),  # SEB
  _ClearingRange(9130, 9149, 1, 1),  # SEB
  _ClearingRange(9170, 9179, 1, 1),  # IKANO Bank
  _ClearingRange(9230, 9239, 1, 1),  # Marginalen Bank
  _ClearingRange(9250, 9259, 1, 1),  # SBAB
  _ClearingRange(9270, 9279, 1, 1),  # ICA Banken
  _ClearingRange(9280, 9289, 1, 1),  # Resurs Bank
  _ClearingRange(9400, 9449, 1, 1),  # Forex Bank: not in the 2024-02-22 document, see the header
  _ClearingRange(9460, 9469, 1, 1),  # Santander Consumer Bank
  _ClearingRange(9580, 9589, 1, 1),  # Aion Bank
  _ClearingRange(9630, 9639, 1, 1),  # Lån & Spar Bank Sverige
  _ClearingRange(9680, 9689, 1, 1),  # BlueStep Finans
  # Type 1, comment 2: the whole clearing + 7 account digits.
  _ClearingRange(2300, 2399, 1, 2),  # Ålandsbanken Sverige
  _ClearingRange(4000, 4999, 1, 2),  # Nordea
  _ClearingRange(9020, 9029, 1, 2),  # Länsförsäkringar Bank
  _ClearingRange(9040, 9049, 1, 2),  # Citibank
  _ClearingRange(9100, 9109, 1, 2),  # Nordnet Bank
  _ClearingRange(9150, 9169, 1, 2),  # Skandiabanken
  _ClearingRange(9190, 9199, 1, 2),  # DNB Bank
  _ClearingRange(9260, 9269, 1, 2),  # DNB Bank
  _ClearingRange(9390, 9399, 1, 2),  # Landshypotek
  _ClearingRange(9470, 9479, 1, 2),  # BNP Paribas, Sverige filial
  _ClearingRange(9550, 9569, 1, 2),  # Avanza Bank
  _ClearingRange(9590, 9599, 1, 2),  # Erik Penser
  _ClearingRange(9640, 9649, 1, 2),  # NOBA Bank Group
  _ClearingRange(9660, 9669, 1, 2),  # Svea Bank
  _ClearingRange(9670, 9679, 1, 2),  # JAK Medlemsbank
  _ClearingRange(9700, 9709, 1, 2),  # Ekobanken
  _ClearingRange(9710, 9719, 1, 2),  # Lunar Bank
  _ClearingRange(9750, 9759, 1, 2),  # Northmill Bank
  _ClearingRange(9780, 9789, 1, 2),  # Klarna Bank
  _ClearingRange(9880, 9889, 1, 2),  # Riksgälden
  # Type 2, comment 1: 10-digit account, 10-modul.
  _ClearingRange(9180, 9189, 2, 1),  # Danske Bank
  _ClearingRange(9300, 9349, 2, 1),  # Swedbank (f.d. Sparbanken Öresund)
  _ClearingRange(9570, 9579, 2, 1),  # Sparbanken Syd
  _ClearingRange(9890, 9899, 2, 1),  # Riksgälden
  # Type 2, comment 2: 9-digit account, 11-modul.
  _ClearingRange(6000, 6999, 2, 2),  # Handelsbanken
  # Type 2, comment 3: account of up to 10 digits, 10-modul.
  _ClearingRange(8000, 8999, 2, 3),  # Swedbank
  _ClearingRange(9500, 9549, 2, 3),  # Nordea/Plusgirot
  _ClearingRange(9960, 9969, 2, 3),  # Nordea/Plusgirot
)

# Exact-clearing exceptions win over the ranges: Nordea personkonto (Type 2, comment 1), inside the Nordea Type 1 ranges
# 3000-3399 and 3410-3999.
_PERSONKONTO_CLEARINGS = frozenset({3300, 3782})


def _resolve_clearing_rule(clearing4: int) -> _ClearingRule | None:
  """The document's rule for a 4-digit clearing, or None when it lists none."""
  if clearing4 in _PERSONKONTO_CLEARINGS:
    return _ClearingRule(2, 1)
  hit = next((r for r in _CLEARING_RANGES if r.low <= clearing4 <= r.high), None)
  return _ClearingRule(hit.type, hit.comment) if hit else None


def _digits_only(value: str | None) -> str:
  return _NON_DIGITS.sub("", value or "")


def has_swedish_account_checksum_rule(clearing_raw: str | None) -> bool:
  """Whether the clearing's bank has a check-digit rule in the table above. Tells apart the two 'unknown' results of
  validate_swedish_account_checksum: a bank we have no rule for, and an account whose length does not fit its bank's
  rule."""
  clearing = _digits_only(clearing_raw)
  return len(clearing) >= 4 and _resolve_clearing_rule(int(clearing[:4])) is not None


def validate_swedish_account_checksum(clearing_raw: str | None, account_raw: str | None) -> AccountChecksumResult:
  """The check digit(s) of a Swedish clearing/account pair: 'valid' when consistent with the bank's rule, 'invalid'
  when the clearing is recognised but the check digit does not match, 'unknown' when the clearing is not in the table
  or the length is implausible for the bank (silent instead of guessing)."""
  clearing = _digits_only(clearing_raw)
  account = _digits_only(account_raw)
  if len(clearing) < 4 or len(account) == 0:
    return "unknown"

  rule = _resolve_clearing_rule(int(clearing[:4]))
  if rule is None:
    return "unknown"

  if rule.type == 1:
    if len(account) > 7:
      return "unknown"
    full = clearing[:4] + account.rjust(7, "0")  # 11 digits
    checked = full[-10:] if rule.comment == 1 else full
    return "valid" if _mod11_valid(checked) else "invalid"

  # Type 2: the check digit lives in the account.
  if rule.comment == 1:
    if len(account) > 10:
      return "unknown"
    return "valid" if luhn_validate(account.rjust(10, "0")) else "invalid"
  if rule.comment == 2:
    if len(account) > 9:
      return "unknown"
    return "valid" if _mod11_valid(account.rjust(9, "0")) else "invalid"
  # comment 3: Swedbank 8xxx and Nordea/Plusgirot, mod10 over the account. Checked for 6-10 digits; a shorter account
  # stays 'unknown'. A 5-digit Swedbank clearing (8xxxx) carries its own mod10 check digit.
  if len(account) < 6 or len(account) > 10:
    return "unknown"
  account_ok = luhn_validate(account)
  clearing_ok = luhn_validate(clearing) if len(clearing) == 5 and clearing.startswith("8") else True
  return "valid" if account_ok and clearing_ok else "invalid"
