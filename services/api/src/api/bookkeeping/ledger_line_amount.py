"""What amount a journal_entry_line carries, expressed in a currency (port of lib/bookkeeping/ledger-line-amount.ts).

journal_entry_lines.debit_amount / credit_amount are always SEK; `currency` + `amount_in_currency` on the same line
describe the DOCUMENT the line came from. So `line.currency` is a label, never evidence that debit/credit is in that
currency: every site that needs a ledger line's amount in some currency goes through here.

The values are the TS's doubles (`Number(x) || 0`), returned as Decimals of their shortest digits.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

from api.common.js_json import js_to_number
from api.money import from_double


def _js_number(value: Any) -> float:
  """`Number(value)`: null is 0, a string parses as JS parses it (NaN when it isn't a number)."""
  if value is None:
    return 0.0
  if isinstance(value, bool):
    return 1.0 if value else 0.0
  if isinstance(value, str):
    return js_to_number(value)
  return float(value)


def _or_zero(value: Any) -> float:
  """`Number(value) || 0`: NaN and -0 become 0."""
  n = _js_number(value)
  return n if n and not math.isnan(n) else 0.0


def document_currency(code: str | None) -> str:
  """documentCurrency: the unit a document's amounts are quoted in; a missing code has always meant kronor."""
  return code or "SEK"


def _ledger_line_amount_in(line: Mapping[str, Any], currency: str) -> float | None:
  debit = _or_zero(line.get("debit_amount"))
  credit = _or_zero(line.get("credit_amount"))
  if currency == "SEK":
    return debit - credit
  if line.get("currency") != currency:
    return None
  if line.get("amount_in_currency") is None:
    return None
  foreign = _js_number(line.get("amount_in_currency"))
  if not math.isfinite(foreign):
    return None
  magnitude = abs(foreign)
  if debit > 0:
    return magnitude
  if credit > 0:
    return -magnitude
  return 0.0


def ledger_line_amount_in(line: Mapping[str, Any], currency: str) -> Decimal | None:
  """ledgerLineAmountIn: the line's contribution in `currency`, signed like a bank movement (+ in, - out). SEK is
  debit - credit and never None; another currency answers only from `amount_in_currency` on a line labelled with that
  same currency (magnitude from the column, direction from the debit/credit side), else None."""
  value = _ledger_line_amount_in(line, currency)
  return None if value is None else from_double(value)


def ledger_line_side_amount_in(line: Mapping[str, Any], currency: str, side: Literal["debit", "credit"]) -> Decimal | None:
  """ledgerLineSideAmountIn: the positive magnitude booked on `side` in `currency` (a value <= 0 moves the other way).
  SEK reads the requested column gross, never None."""
  if currency == "SEK":
    return from_double(_or_zero(line.get("debit_amount" if side == "debit" else "credit_amount")))
  signed = _ledger_line_amount_in(line, currency)
  if signed is None:
    return None
  return from_double(signed if side == "debit" else -signed)
