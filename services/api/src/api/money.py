"""Money rounding that reproduces Accounted's TS bit for bit (PLAN §4.3).

Accounted computes money in IEEE-754 doubles. Fortknox keeps Decimal end to end, but where the TS rounded, the
port has to land on the very value the TS landed on, or a ported total drifts an öre from the journal Accounted
would have booked. So each helper here takes a Decimal, steps through the same double arithmetic the TS did, and
hands back the Decimal whose digits are that double's shortest round-trip form, the digits `String(n)` prints in JS
and `repr` prints in Python. Never build a Decimal straight from a float: `Decimal(1.01)` is
1.0100000000000000088817841970012523233890533447265625, while the TS value printed as 1.01.

Both helpers are pinned by golden parity fixtures recorded from Node (`api/tests/parity/money/`).

`round_ore` and the constants are the port of `src/lib/money.ts` (ported early by platform.api.02 and finished by
platform.api.06); `js_round2` is the inline idiom PLAN §4.3 names.
"""

import math
from collections.abc import Iterable
from decimal import Decimal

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
