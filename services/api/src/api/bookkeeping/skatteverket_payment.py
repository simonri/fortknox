"""Whether a bank line pays Skatteverket (port of lib/bookkeeping/skatteverket-payment.ts, bookkeeping.api.15).

Ported early by bookkeeping.delta.19: the counterparty templates never learn from nor match such a line (crm#1275).

Such a payment moves money to the company's skattekonto and nothing else: it is not earmarked for a tax (SFL 62 kap.
11 §), so the bank line is booked against the skattekonto account and the liabilities it pays are cleared from the
skattekontoutdrag. Money in from Skatteverket is left out on purpose: a ROT/RUT payout lands in the bank and settles a
receivable or, under kontantmetoden, a sale.
"""

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from api.common.js_regex import js_re
from api.money import to_double

# Skatteverket's bankgiro for the skattekonto, digits only.
SKATTEKONTO_BANKGIRO_DIGITS = "50501055"

_SKATTEVERKET = "skatteverket"

# "SKV: Bg-bet. via internet": the bank's short name for Skatteverket, first on the line.
_SKV_PREFIX = js_re(r"^\s*skv(\s|:|$)", "i")

# "BG 5050-1055", "BG 0000050501055": the bank pads the bankgiro with zeros.
_SKATTEKONTO_BANKGIRO = js_re(r"\b(?:bg|bankgiro)\s*0*5050-?1055\b", "i")

_NON_DIGIT = re.compile(r"[^0-9]")
_LEADING_ZEROS = re.compile(r"^0+")


def _is_letter(c: str) -> bool:
  return unicodedata.category(c).startswith("L")


def _names_skatteverket(s: str) -> bool:
  """`/(^|[^\\p{L}])skatteverket([^\\p{L}]|$)/iu`: the word with no letter on either side, case-insensitively."""
  n = len(_SKATTEVERKET)
  for start in range(len(s) - n + 1):
    if any(s[start + j].lower() != _SKATTEVERKET[j] for j in range(n)):
      continue
    before_ok = start == 0 or not _is_letter(s[start - 1])
    after_ok = start + n == len(s) or not _is_letter(s[start + n])
    if before_ok and after_ok:
      return True
  return False


def _js_number(value: Any) -> float:
  if isinstance(value, str):
    try:
      return float(value.strip() or "0")
    except ValueError:
      return float("nan")
  if value is None:
    return 0.0
  return to_double(value)


def is_skatteverket_payment(tx: Mapping[str, Any]) -> bool:
  """Whether a bank line pays Skatteverket: money out, named Skatteverket ("SKATTEVERKET", "SKV:") or sent to the
  skattekonto's bankgiro 5050-1055."""
  if not (_js_number(tx.get("amount")) < 0):
    return False
  texts = [s for s in (tx.get("merchant_name"), tx.get("original_description"), tx.get("description")) if isinstance(s, str) and len(s) > 0]
  if any(_names_skatteverket(s) or _SKV_PREFIX.search(s) or _SKATTEKONTO_BANKGIRO.search(s) for s in texts):
    return True
  account = tx.get("counterparty_account") or ""
  return _LEADING_ZEROS.sub("", _NON_DIGIT.sub("", str(account)), count=1) == SKATTEKONTO_BANKGIRO_DIGITS
