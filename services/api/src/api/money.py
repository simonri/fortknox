"""Money rounding that reproduces Accounted's TS bit for bit (PLAN §4.3).

Accounted computes money in IEEE-754 doubles. Fortknox keeps Decimal end to end, but where the TS rounded, the
port has to land on the very value the TS landed on, or a ported total drifts an öre from the journal Accounted
would have booked. So each helper here takes a Decimal, steps through the same double arithmetic the TS did, and
hands back the Decimal whose digits are that double's shortest round-trip form, the digits `String(n)` prints in JS
and `repr` prints in Python. Never build a Decimal straight from a float: `Decimal(1.01)` is
1.0100000000000000088817841970012523233890533447265625, while the TS value printed as 1.01.

Both helpers are pinned by golden parity fixtures recorded from Node (`api/tests/parity/money/`).

`round_ore`, the other helpers and the constants are the port of `src/lib/money.ts` (ported early by platform.api.02,
finished by platform.api.06, brought to f55bc8614 by platform.delta.07: multiply_ore, the whole-krona helpers, the
amount parsers and the amount-field formatter); `js_round2` is the inline idiom PLAN §4.3 names.
"""

import math
from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal

from api.common.js_regex import js_re

type Number = Decimal | int | float | str

ORE_ROUNDING_SETTLEMENT_MAX = Decimal("1.0")
"""Largest |bank payment - amount owed| (exclusive) treated as öresavrundning; see `money.ts`."""

ORE_ROUNDING_ACCOUNT = "3740"
"""BAS 3740 Öres- och kronutjämning, the account that absorbs öre rounding so a verifikat balances."""

ORE_TOLERANCE = Decimal("0.005")
"""Half an öre: the strictest meaningful threshold for comparing two öre-rounded amounts. Any larger difference is a
real one-öre discrepancy, not float drift. Not the settlement band (`ORE_ROUNDING_SETTLEMENT_MAX`)."""

_ORE_TOLERANCE_DOUBLE = 0.005

_TWO_52 = 2.0**52


def to_double(x: Number) -> float:
  """The double the TS held for `x`: `Number("<x>")`, correctly rounded."""
  if isinstance(x, float):
    return x
  if isinstance(x, bool):
    raise TypeError("a bool is not an amount")
  return float(Decimal(x) if isinstance(x, str | int) else x)


def from_double(f: float) -> Decimal:
  """The Decimal of a double's shortest round-trip digits, the value `String(f)` prints in JS (signed zero kept)."""
  return Decimal(repr(f)) if math.isfinite(f) else Decimal(str(f).replace("inf", "Infinity"))


def js_math_round(v: float) -> float:
  """JS `Math.round(v)`: nearest integer, exact halves toward +Infinity, -0 for -0.5 <= v < 0, NaN/±Infinity kept.

  Not `math.floor(v + 0.5)`: that addition rounds itself, wrongly giving 1 for 0.49999999999999994 and 2^52 + 2
  for the odd integer 2^52 + 1, and it gives +0 where JS gives -0.
  """
  if not math.isfinite(v) or v == 0 or abs(v) >= _TWO_52:
    return v  # already integral (or not a number at all)
  if -0.5 <= v < 0:
    return -0.0
  r = math.floor(v)
  # v - floor(v) is exact below 2^52, so this is the true fractional part.
  return float(r + 1) if v - r >= 0.5 else float(r)


def js_round2(x: Number) -> Decimal:
  """`Math.round(x * 100) / 100` exactly as JS evaluates it, for TS that used that inline idiom.

  Faithful, flaws included: 1.005 is the double 1.00499999999999989…, times 100 is 100.49999999999999, so the
  result is 1 (not 1.01). Use `round_ore` where the TS called `roundOre`.
  """
  return from_double(js_math_round(to_double(x) * 100) / 100)


def _shift_decimal(f: float, exp: int) -> float:
  """`shiftDecimal`: move the decimal point of f's shortest digits by exp places, then back to the nearest double.

  Mirrors the TS string edit, quirks included: `String(-0)` is "0", so -0 comes back +0 (a sub-öre negative rounds
  to 0, not -0), and "Infinity" has no exponent to edit, so `Number("Infinitye-2")` is NaN (the largest doubles,
  which overflow on the way up, come back NaN).
  """
  if f == 0:
    return 0.0
  if not math.isfinite(f):
    return math.nan
  return float(Decimal(repr(f)).scaleb(exp))


def round_ore_double(f: float) -> float:
  """`roundOre` on a double, returning a double: for ports that keep computing in the TS's float arithmetic."""
  if f == 0 or not math.isfinite(f):
    return f
  return _shift_decimal(js_math_round(_shift_decimal(f, 2)), -2)


def round_ore(x: Number) -> Decimal:
  """Port of `roundOre`: round to the öre on the value's shortest decimal digits, not on its binary expansion.

  Exact halves round up for positive amounts (1.005 -> 1.01, 10.075 -> 10.08) and toward +Infinity for negative
  ones (-1.005 -> -1.00), Math.round's own asymmetry, which Accounted keeps on purpose so credit notes cancel
  their invoices to the öre. Zero keeps its sign; NaN and ±Infinity pass through.
  """
  return from_double(round_ore_double(to_double(x)))


def truncate_to_whole_kronor(x: Number) -> Decimal:
  """Port of `truncateToWholeKronor`: drop the öre (öretal bortfaller, SFF 2011:1261 22 kap. 1 §), the amount rule
  for everything Skatteverket-bound. Truncation toward zero, not rounding: 16 073,84 is 16 073 and -16 073,84 is
  -16 073. Runs through `roundOre` first so drift just below an integer cannot lose a krona; a -0 comes back 0."""
  rounded = round_ore_double(to_double(x))
  if not math.isfinite(rounded):
    return from_double(rounded)
  whole = float(math.trunc(rounded))
  return from_double(0.0 if whole == 0 else whole)


def equal_ore(a: Number, b: Number) -> bool:
  """Port of `equalOre`: the two amounts are equal to the öre, `Math.abs(a - b) <= ORE_TOLERANCE` in doubles."""
  return abs(to_double(a) - to_double(b)) <= _ORE_TOLERANCE_DOUBLE


def is_zero_ore(x: Number) -> bool:
  """Port of `isZeroOre`: `Math.abs(n) <= ORE_TOLERANCE` in doubles."""
  return abs(to_double(x)) <= _ORE_TOLERANCE_DOUBLE


def sum_ore(values: Iterable[Number]) -> Decimal:
  """Port of `sumOre`: the doubles summed left to right (the TS's `reduce`, not a compensated sum), then one
  `roundOre` on the total, which is how a verifikat is totalled."""
  total = 0.0
  for value in values:
    total += to_double(value)
  return round_ore(total)


def multiply_ore(a: Number, b: Number) -> Decimal:
  """Port of `multiplyOre`: `a × b` rounded to the öre, half away from zero, computed on the decimals the two numbers
  are written with rather than on their binary floats: what PostgreSQL's `round(a * b, 2)` on numeric answers. A
  foreign invoice's SEK total (total × exchange rate) is judged by both the attest rules here and in SQL, and the
  float product can land on the wrong side of a half öre (33.33 × 11.5 is 383.29499… as a double, 383.295 in
  decimals: 383.30). NaN for a non-finite factor; a plain 0 under half an öre, never -0."""
  fa, fb = to_double(a), to_double(b)
  if not math.isfinite(fa) or not math.isfinite(fb):
    return Decimal("NaN")
  if fa == 0 or fb == 0:
    return Decimal(0)
  with localcontext() as ctx:
    ctx.prec = 1000
    product = Decimal(repr(abs(fa))) * Decimal(repr(abs(fb)))
    ore = product.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
  # The nearest double to the exact öre amount, as `Number(`${ore}e-2`)`.
  magnitude = float(ore)
  return from_double(-magnitude if (fa < 0) != (fb < 0) and magnitude != 0 else magnitude)


def round_to_whole_kronor(x: Number) -> Decimal:
  """Port of `roundToWholeKronor`: the nearest whole krona, 50 öre up (Math.round's half toward +Infinity, so -0,50
  becomes 0, not -1). For recipients that ask for whole kronor without the tax rule that drops öre (Fora's
  payAmount); anything Skatteverket-bound uses `truncate_to_whole_kronor`. Runs through `roundOre` first so IEEE drift
  cannot flip the krona; a -0 comes back 0."""
  whole = js_math_round(round_ore_double(to_double(x)))
  return from_double(0.0 if whole == 0 else whole)


def whole_krona_percentage(amount: Number, percentage: Number) -> Decimal:
  """Port of `wholeKronaPercentage`: a percentage of an amount in whole kronor, öretal dropped, how every
  percentage-based skatteavdrag is stated (SFF 2011:1261 22 kap. 1 §). Computed in integer öre and hundredths of a
  percent, so float noise cannot lose a krona (0.7 % of 1 000 kr is 7 kr, not 6); truncated toward zero, and a -0
  comes back 0."""
  amount_ore = js_math_round(to_double(amount) * 100)
  percentage_hundredths = js_math_round(to_double(percentage) * 100)
  quotient = (amount_ore * percentage_hundredths) / 1_000_000
  if not math.isfinite(quotient):
    return from_double(quotient)
  whole = float(math.trunc(quotient))
  return from_double(0.0 if whole == 0 else whole)


type DecimalMark = Literal[".", ","]
"""The character a file writes between kronor and öre."""

_WHITESPACE = js_re(r"\s")
_UNICODE_MINUS = js_re("−")
_TRAILING_KR = js_re(r"kr$", "i")
_LEADING_DASH = js_re("^[−‐-—]")
_LEADING_PLUS = js_re(r"^\+")
_DOT_GROUPED = js_re(r"^-?\d{1,3}(\.\d{3})+$")
_COMMA_GROUPED = js_re(r"^-?\d{1,3}(,\d{3})+$")
_AMOUNT_CHARS = js_re(r"^-?[\d.,]+$")
_WHOLE = js_re(r"^-?\d*$")
_FRACTION = js_re(r"^\d*$")
_AMOUNT_TERM = js_re(r"^-?\d+(\.\d{1,2})?$")


def _normalized(n: float) -> Decimal:
  """A parsed or rounded amount, -0 as 0 (`n === 0 ? 0 : n`)."""
  return from_double(0.0 if n == 0 else n)


def parse_decimal_input(text: str | None) -> Decimal | None:
  """Port of `parseDecimalInput`: a decimal number a person typed or pasted into a form field, as written (no
  rounding), or None when the text is not one unambiguous number. For money use `parse_amount_input`.

  Accepts what Swedish users enter: space-grouped thousands ("12 345,67", NBSP and narrow NBSP included), a decimal
  comma or dot, and a Unicode minus as well as a hyphen. When both a comma and a dot appear, the last is the decimal
  and the other must group whole thousands; anything else ambiguous ("1.234.567", "12,3,4") is refused, since a
  wrong guess moves the amount by a factor of a thousand."""
  if text is None:
    return None
  n = _parse_amount_text(_UNICODE_MINUS.sub("-", _WHITESPACE.sub("", text)), dot_thousands=False)
  return None if n is None else from_double(n)


def parse_swedish_amount(value: str | Number | None, decimal_mark: DecimalMark | None = None) -> Decimal | None:
  """Port of `parseSwedishAmount`: an amount from a bank statement, a skattekonto export or an opening-balance sheet,
  the one parser every file importer reads amounts with, rounded to the öre. None when the cell is not one amount.

  The grammar of `parse_amount_input`, plus what files carry: a Unicode minus or dash lookalike (U+2212,
  U+2010-U+2014) or a leading plus as the sign, a trailing "kr", and dot-grouped thousands without a decimal
  ("1.234"). A number (a spreadsheet cell) is rounded as is. With `decimal_mark` (from `infer_decimal_mark` over the
  whole column, or the bank's documented format) that mark is the only decimal and the other may only group whole
  thousands (crm#1528)."""
  if value is None:
    return None
  if not isinstance(value, str):
    f = to_double(value)
    if not math.isfinite(f):
      return None
    return _normalized(round_ore_double(f))
  compact = _compact_amount_text(value)
  n = _parse_with_decimal_mark(compact, decimal_mark) if decimal_mark else _parse_amount_text(compact, dot_thousands=True)
  if n is None:
    return None
  return _normalized(round_ore_double(n))


def infer_decimal_mark(cells: Iterable[str | None]) -> DecimalMark | None:
  """Port of `inferDecimalMark`: the decimal mark a column of amount cells proves, or None when no cell decides it or
  the cells contradict each other. A cell decides when it carries both marks (the last is the decimal) or one mark
  that cannot be a thousands grouping ("349.00", "1422.190", "0,5"); "1.234" and "349.000" decide nothing alone."""
  found: DecimalMark | None = None
  for cell in cells:
    if not cell:
      continue
    mark = _cell_decimal_mark(_compact_amount_text(cell))
    if mark is None:
      continue
    if found is not None and found != mark:
      return None
    found = mark
  return found


def _compact_amount_text(value: str) -> str:
  compact = _WHITESPACE.sub("", value)
  compact = _TRAILING_KR.sub("", compact, count=1)
  compact = _LEADING_DASH.sub("-", compact, count=1)
  return _LEADING_PLUS.sub("", compact, count=1)


def _cell_decimal_mark(compact: str) -> DecimalMark | None:
  if not _AMOUNT_CHARS.search(compact):
    return None
  last_comma = compact.rfind(",")
  last_dot = compact.rfind(".")
  if last_comma != -1 and last_dot != -1:
    return "," if last_comma > last_dot else "."
  if last_dot != -1:
    return None if _DOT_GROUPED.search(compact) else "."
  if last_comma != -1:
    return None if _COMMA_GROUPED.search(compact) else ","
  return None


def _parse_with_decimal_mark(compact: str, mark: DecimalMark) -> float | None:
  """The amount grammar with a known decimal mark: at most one of it, and the other mark only as a thousands
  grouping."""
  at = compact.find(mark)
  if at != compact.rfind(mark):
    return None
  whole = compact if at == -1 else compact[:at]
  fraction = "" if at == -1 else compact[at + 1 :]
  group = "," if mark == "." else "."
  if group in whole:
    if not (_DOT_GROUPED if group == "." else _COMMA_GROUPED).search(whole):
      return None
    whole = whole.replace(group, "")
  return _finish_amount(whole, fraction)


def _parse_amount_text(compact: str, *, dot_thousands: bool) -> float | None:
  """The amount grammar both parsers share, on whitespace-free text: an optional hyphen sign, digits, and at most one
  decimal mark. When both a comma and a dot appear the last is the decimal and the other must group whole thousands.
  `dot_thousands` also reads a dot-only strict thousands grouping ("1.234") as thousands."""
  if dot_thousands and _DOT_GROUPED.search(compact):
    return _finish_amount(compact.replace(".", ""), "")
  last_sep = max(compact.rfind(","), compact.rfind("."))
  whole = compact if last_sep == -1 else compact[:last_sep]
  fraction = "" if last_sep == -1 else compact[last_sep + 1 :]
  if last_sep != -1:
    group_sep = "." if compact[last_sep] == "," else ","
    if group_sep in whole:
      if not (_DOT_GROUPED if group_sep == "." else _COMMA_GROUPED).search(whole):
        return None
      whole = whole.replace(group_sep, "")
  return _finish_amount(whole, fraction)


def _finish_amount(whole: str, fraction: str) -> float | None:
  if not _WHOLE.search(whole) or not _FRACTION.search(fraction):
    return None
  if whole.replace("-", "", 1) == "" and fraction == "":
    return None
  # `Number(text)`: "-.5" and ".5" read as -0.5 and 0.5, as in JS.
  n = float(f"{whole}.{fraction}" if fraction else whole)
  if not math.isfinite(n):
    return None
  return 0.0 if n == 0 else n


def parse_amount_input(text: str | None) -> Decimal | None:
  """Port of `parseAmountInput`: an amount a person typed or pasted into a form field, rounded to the öre with
  `round_ore`; the grammar of `parse_decimal_input`. None when the text is not one unambiguous amount."""
  n = parse_decimal_input(text)
  if n is None:
    return None
  return _normalized(round_ore_double(to_double(n)))


def parse_amount_term(term: str) -> Decimal | None:
  """Port of `parseAmountTerm`: "14 000", "17 500,50", "17500.50", "-17500", "12 500 kr" as a magnitude (absolute
  value), None when not an amount. A trailing "kr" is what an amount copied from a list carries. The sign is
  discarded: credit notes store negative totals, and a user searching a belopp thinks in magnitudes."""
  compact = _TRAILING_KR.sub("", _WHITESPACE.sub("", term), count=1).replace(",", ".", 1)
  if not _AMOUNT_TERM.search(compact):
    return None
  value = float(compact)
  return from_double(abs(value)) if math.isfinite(value) else None


def format_amount_input(x: Number, decimal: DecimalMark = ",") -> str:
  """Port of `formatAmountInput`: an amount as the value of an amount field, rounded to the öre, two decimals, no
  grouping, so `parse_amount_input` reads it back unchanged ("1234,50"). `decimal` is ',' for the text fields Swedish
  users type into and '.' for a number input. Replaces `toFixed(2)`, which rounds 1.005 down to "1.00"."""
  rounded = round_ore_double(to_double(x))
  if math.isnan(rounded):
    text = "NaN"
  elif math.isinf(rounded):
    text = "∞" if rounded > 0 else "-∞"
  else:
    # Intl.NumberFormat('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2, useGrouping: false}) of a value
    # roundOre left with at most two decimals: its digits, padded to two decimals, never an exponent.
    text = f"{from_double(0.0 if rounded == 0 else rounded):.2f}"
  return text.replace(".", ",", 1) if decimal == "," else text
