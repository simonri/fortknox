"""The giro numbers a bank row names its counterparty by (src/lib/transactions/giro-counterparty.ts, banking.api.18).

Behaving stub (PLAN 4.10, RULINGS 1) for documents.api.04: match on arrival's rules (api.documents.bank_match.decide)
take giroKey and counterpartyGiroDigits from their owner, and the decide tests run them for real, as the TS tests did.
This is the TS body of those two exports and the private helpers they read; banking.api.18 ports the rest of the file
(the register, the reading, the messages) here and closes the stubs row.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import to_double
from api.payment_files.luhn import validate_bankgiro_number, validate_plusgiro_number

type GiroScheme = Literal["bankgiro", "plusgiro"]

_NON_DIGITS = js_re(r"\D", "g")
_LEADING_ZEROS = js_re(r"^0+")


def giro_key(value: str | None) -> str:
  """Digits without leading zeros: banks pad giro numbers to 10 or 13 digits ("BG 0000005786439")."""
  return _LEADING_ZEROS.sub("", _NON_DIGITS.sub("", value or ""), count=1)


def _is_valid(digits: str, scheme: GiroScheme) -> bool:
  return validate_plusgiro_number(digits) if scheme == "plusgiro" else validate_bankgiro_number(digits)


def _bank_text(row: Mapping[str, Any]) -> str:
  """What the bank wrote: the ingest-time text, not a title the person edited."""
  return js_trim(row.get("original_description") or row.get("description") or "")


# Bankgirot's phrasing for a settlement through the company's own giro, as the Swedish banks print it (observed on
# production rows). Each captures the giro number.
_OWN_DEPOSIT_PHRASES = (
  js_re(r"^BG\s*0*(\d{3,4}-?\d{4})(?:\s+\d+)?$", "i"),  # SEB, Open Payments: "BG 123-4567  00012"
  js_re(r"^BGGIRERING\s*0*(\d{7,8})(?:\s+\d+)?$", "i"),  # Danske Bank
  js_re(r"^BI\s+0*(\d{7,8})(?:\s+\d+)?$", "i"),  # Danske Bank
  js_re(r"^0*(\d{7,8}):?\s*Bankgiro\s*inbetalning$", "i"),  # Swedbank statement file
  js_re(r"^0*(\d{7,8})\s+BG-IN[SB]\S*$", "i"),  # Länsförsäkringar: "1234567 BG-INSÄTTNING"
)
_OWN_PAYOUT_PHRASES = (
  js_re(r"^LB[A-Z]?\s*0*(\d{3,4}-?\d{4})$", "i"),  # SEB leverantörsbetalningar: "LBE 123-4567", "LBS1234-5678"
)
# Swedbank's feed says only "Bankgiro inbetalning" and sends the number as the reference.
_BARE_DEPOSIT_PHRASE = js_re(r"^Bankgiro\s*inbetalning$", "i")
_BARE_REFERENCE = js_re(r"^\s*0*\d{7,8}\s*$")


def _amount(row: Mapping[str, Any]) -> float:
  return to_double(row.get("amount") or 0)


def _own_phrase(row: Mapping[str, Any]) -> bool:
  text = _bank_text(row)
  if not text:
    return False
  amount = _amount(row)
  phrases = _OWN_DEPOSIT_PHRASES if amount > 0 else _OWN_PAYOUT_PHRASES if amount < 0 else ()
  for pattern in phrases:
    m = pattern.search(text)
    if m:
      return validate_bankgiro_number(giro_key(m.group(1)))
  if amount > 0 and _BARE_DEPOSIT_PHRASE.search(text) and _BARE_REFERENCE.search(row.get("reference") or ""):
    return validate_bankgiro_number(giro_key(row.get("reference")))
  return False


class _Candidate(TypedDict):
  digits: str
  # None when the number alone does not say which giro it is.
  scheme: GiroScheme | None
  # A bare 7-8 digit number: only trusted when it equals the company's own giro.
  bare: bool


_PREFIXED_GIRO = js_re(r"\b(BG|PG)\s*0*(\d{3,4}-\d{4}|\d{1,7}-\d|\d{2,8})(?![\d-])", "gi")
_HYPHENATED_BG = js_re(r"(?<![\d-])(\d{3,4}-\d{4})(?![\d-])", "g")
_BARE_NUMBER = js_re(r"(?<![\d-])0*(\d{7,8})(?![\d-])", "g")
_ACCOUNT_BG = js_re(r"^0*\d{3,4}-\d{4}$")
_ACCOUNT_PG = js_re(r"^0*\d{1,7}-\d$")
_ACCOUNT_BARE = js_re(r"^0*\d{5,8}$")


def _candidates(row: Mapping[str, Any]) -> list[_Candidate]:
  out: list[_Candidate] = []

  def push(c: _Candidate) -> None:
    if len(c["digits"]) < 2:
      return
    scheme = c["scheme"]
    valid = _is_valid(c["digits"], scheme) if scheme else validate_bankgiro_number(c["digits"]) or validate_plusgiro_number(c["digits"])
    if valid and not any(o["digits"] == c["digits"] and o["bare"] == c["bare"] for o in out):
      out.append(c)

  account = js_trim(row.get("counterparty_account") or "")
  if _ACCOUNT_BG.search(account):
    push({"digits": giro_key(account), "scheme": "bankgiro", "bare": False})
  elif _ACCOUNT_PG.search(account):
    push({"digits": giro_key(account), "scheme": "plusgiro", "bare": False})
  elif _ACCOUNT_BARE.search(account):
    push({"digits": giro_key(account), "scheme": None, "bare": False})

  text = f"{_bank_text(row)} {row.get('merchant_name') or ''}"
  for m in _PREFIXED_GIRO.finditer(text):
    push({"digits": giro_key(m.group(2)), "scheme": "plusgiro" if m.group(1).upper() == "PG" else "bankgiro", "bare": False})
  for m in _HYPHENATED_BG.finditer(text):
    push({"digits": giro_key(m.group(1)), "scheme": "bankgiro", "bare": False})
  for m in _BARE_NUMBER.finditer(text):
    push({"digits": giro_key(m.group(1)), "scheme": None, "bare": True})
  return out


def counterparty_giro_digits(row: Mapping[str, Any]) -> list[str]:
  """The giro numbers that identify the row's counterparty, for matching it to a supplier invoice: the bank's
  counterparty account and BG/PG numbers in its text. Empty for Bankgirot's settlement through the company's own giro,
  whose printed number is never the payee's."""
  if _own_phrase(row):
    return []
  return list(dict.fromkeys(c["digits"] for c in _candidates(row) if not c["bare"]))
