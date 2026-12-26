"""Finds an opening balance file's columns (port of src/lib/import/opening-balance/column-detector.ts): by header first,
then by what the columns hold."""

import math
import re
from collections.abc import Callable, Sequence

from api.common.js_number import js_parse_float
from api.common.zod import js_trim
from api.money import js_round2
from api.sie.opening_balance.types import DetectedColumns

ACCOUNT_NUMBER_KEYWORDS = ("konto", "kontonr", "kontonummer", "kto", "account", "account_number", "account number", "acct", "nr")
ACCOUNT_NAME_KEYWORDS = ("kontonamn", "benämning", "namn", "name", "account name", "description", "benamning", "text", "beteckning")
DEBIT_KEYWORDS = ("debet", "debit", "deb")
CREDIT_KEYWORDS = ("kredit", "credit", "kred", "cred")
BALANCE_KEYWORDS = (
  "saldo",
  "balans",
  "balance",
  "ib",
  "ingående",
  "ingaende",
  "ingående balans",
  "opening",
  "opening balance",
  "belopp",
  "amount",
)

_ACCOUNT_NUMBER = re.compile(r"[0-9]{4}")
_SPACE = re.compile("[\\s\ufeff]")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def no_columns() -> DetectedColumns:
  return {
    "account_number_col": 0,
    "account_name_col": None,
    "layout": "net",
    "balance_col": None,
    "debit_col": None,
    "credit_col": None,
    "confidence": 0,
  }


def _matches(header: str, keywords: Sequence[str]) -> bool:
  normalized = re.sub(r"[_\-./]", " ", js_trim(header.lower()))
  return any(keyword in normalized for keyword in keywords)


def _share(values: Sequence[str], test: Callable[[str], bool]) -> float:
  """The share of the non-empty values that pass."""
  filled = [trimmed for value in values if (trimmed := js_trim(value))]
  return sum(map(test, filled)) / len(filled) if filled else 0


def _is_account_number(value: str) -> bool:
  return _ACCOUNT_NUMBER.fullmatch(value) is not None


def _is_amount(value: str) -> bool:
  """Swedish decimal commas and thousands separators included."""
  cleaned = _SPACE.sub("", value).replace(".", "").replace(",", ".", 1)
  return _NUMBER.fullmatch(cleaned) is not None and math.isfinite(js_parse_float(cleaned))


def detect_columns(headers: Sequence[str], data_rows: Sequence[Sequence[str]]) -> DetectedColumns:
  def column(index: int) -> list[str]:
    return [row[index] if index < len(row) else "" for row in data_rows]

  # Each header takes the first role it matches that no earlier header has.
  keywords = {
    "account": ACCOUNT_NUMBER_KEYWORDS,
    "name": ACCOUNT_NAME_KEYWORDS,
    "debit": DEBIT_KEYWORDS,
    "credit": CREDIT_KEYWORDS,
    "balance": BALANCE_KEYWORDS,
  }
  found: dict[str, int] = {}
  for index, header in enumerate(headers):
    role = next((role for role, words in keywords.items() if role not in found and _matches(header, words)), None)
    if role is not None:
      found[role] = index

  if "account" not in found:
    best = 0.0
    for index in range(len(headers)):
      score = _share(column(index), _is_account_number)
      if score > best and score >= 0.5:
        best = score
        found["account"] = index
  if "account" not in found:
    return no_columns()
  account, name = found["account"], found.get("name")
  debit, credit, balance = found.get("debit"), found.get("credit"), found.get("balance")

  if debit is None and credit is None and balance is None:
    numeric = [i for i in range(len(headers)) if i not in (account, name) and _share(column(i), _is_amount) >= 0.5]
    if len(numeric) == 1:
      balance = numeric[0]
    elif numeric:
      debit, credit = numeric[0], numeric[1]

  both = debit is not None and credit is not None
  if not both and balance is None:
    # Only one side found: a net balance.
    balance = debit if debit is not None else credit
    debit = credit = None

  confidence = 0.4
  if both or balance is not None:
    confidence = min((0.9 if name is not None else 0.8) + _share(column(account), _is_account_number) * 0.1, 1)

  return {
    "account_number_col": account,
    "account_name_col": name,
    "layout": "debit_credit" if both else "net",
    "balance_col": balance,
    "debit_col": debit,
    "credit_col": credit,
    "confidence": float(js_round2(confidence)),
  }
