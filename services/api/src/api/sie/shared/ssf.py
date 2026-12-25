"""How a spreadsheet shows a cell: a number under its number format (a port of SheetJS 0.20.3's SSF, the formatter behind
the text the register imports read). Kept as SheetJS answers, including where Excel would differ: the import's column
detection and amount reading were written against this text. Money never passes here: this is display text.

Left out: SheetJS's Hijri and Thai calendars and its Chinese AM/PM format, which render as an unformatted value.
"""

import datetime
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, ROUND_HALF_UP, Context, Decimal
from typing import Final

from api.common.js_json import js_number

GENERAL: Final = "General"

FORMATS: Final[dict[int, str]] = {
  0: GENERAL,
  1: "0",
  2: "0.00",
  3: "#,##0",
  4: "#,##0.00",
  9: "0%",
  10: "0.00%",
  11: "0.00E+00",
  12: "# ?/?",
  13: "# ??/??",
  14: "m/d/yy",
  15: "d-mmm-yy",
  16: "d-mmm",
  17: "mmm-yy",
  18: "h:mm AM/PM",
  19: "h:mm:ss AM/PM",
  20: "h:mm",
  21: "h:mm:ss",
  22: "m/d/yy h:mm",
  37: "#,##0 ;(#,##0)",
  38: "#,##0 ;[Red](#,##0)",
  39: "#,##0.00;(#,##0.00)",
  40: "#,##0.00;[Red](#,##0.00)",
  45: "mm:ss",
  46: "[h]:mm:ss",
  47: "mmss.0",
  48: "##0.0E+0",
  49: "@",
}
"""The number formats a workbook uses by id without defining them."""

_IMPLICIT: Final[dict[int, str]] = {
  5: '"$"#,##0_);\\("$"#,##0\\)',
  6: '"$"#,##0_);[Red]\\("$"#,##0\\)',
  7: '"$"#,##0.00_);\\("$"#,##0.00\\)',
  8: '"$"#,##0.00_);[Red]\\("$"#,##0.00\\)',
  **dict.fromkeys((27, 28, 29, 30, 31, 36, 50, 51, 52, 53, 54, 55, 56, 57, 58, 71, 72), "m/d/yy"),
  **dict.fromkeys((32, 33, 34, 35, 77), "h:mm:ss"),
  41: '_(* #,##0_);_(* (#,##0);_(* "-"_);_(@_)',
  42: '_("$"* #,##0_);_("$"* (#,##0);_("$"* "-"_);_(@_)',
  43: '_(* #,##0.00_);_(* (#,##0.00);_(* "-"??_);_(@_)',
  44: '_("$"* #,##0.00_);_("$"* (#,##0.00);_("$"* "-"??_);_(@_)',
  59: "0",
  60: "0.00",
  61: "#,##0",
  62: "#,##0.00",
  63: '"$"#,##0_);\\("$"#,##0\\)',
  64: '"$"#,##0_);[Red]\\("$"#,##0\\)',
  65: '"$"#,##0.00_);\\("$"#,##0.00\\)',
  66: '"$"#,##0.00_);[Red]\\("$"#,##0.00\\)',
  67: "0%",
  68: "0.00%",
  69: "# ?/?",
  70: "# ??/??",
  73: "d-mmm-yy",
  74: "d-mmm",
  75: "mmm-yy",
  76: "h:mm",
  78: "m/d/yy h:mm",
  79: "mm:ss",
  80: "[h]:mm:ss",
  81: "mmss.0",
}

_DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")

_EXACT = Context(prec=400, Emax=MAX_EMAX, Emin=MIN_EMIN)


class FormatError(ValueError):
  """A number format SheetJS throws on; its caller then shows the value unformatted."""


def format_by_id(format_id: int, custom: dict[int, str]) -> str:
  """The format a cell's number format id names, among the workbook's own and the built-in ones."""
  return custom.get(format_id) or FORMATS.get(format_id) or _IMPLICIT.get(format_id) or GENERAL


# ── JavaScript number text ───────────────────────────────────────────────────────────────────────────────────────


def _js(value: float) -> str:
  return js_number(value + 0.0)


def _round(value: float) -> float:
  return float(math.floor(value + 0.5)) if math.isfinite(value) else value


def _is_int32(value: float) -> bool:
  return -(2**31) <= value < 2**31 and value == math.trunc(value)


def _to_fixed(value: float, digits: int) -> str:
  if abs(value) >= 1e21:
    return _js(value)
  return f"{Decimal(value + 0.0 if value else 0.0).quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP, _EXACT):f}"


def _to_exponential(value: float, digits: int) -> str:
  if value == 0:
    return f"0{'.' if digits else ''}{'0' * digits}e+0"
  exact = Decimal(value)
  rounded = exact.quantize(Decimal(1).scaleb(exact.adjusted() - digits), ROUND_HALF_UP, _EXACT)
  exponent = rounded.adjusted()
  mantissa = "".join(map(str, rounded.as_tuple().digits))[: digits + 1]
  return f"{'-' if value < 0 else ''}{mantissa[0]}{'.' + mantissa[1:] if digits else ''}e{'+' if exponent >= 0 else '-'}{abs(exponent)}"


def _to_precision(value: float, precision: int) -> str:
  if value == 0:
    return _to_fixed(0.0, precision - 1)
  text = _to_exponential(value, precision - 1)
  exponent = int(text.split("e")[1])
  if exponent < -6 or exponent >= precision:
    return text
  return f"{Decimal(value).quantize(Decimal(1).scaleb(exponent - precision + 1), ROUND_HALF_UP, _EXACT):f}"


def _log10_floor(value: float) -> int:
  return math.floor(math.log(abs(value)) * math.log10(math.e))


# ── Dates ────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class DateParts:
  day_number: int
  y: int
  m: int
  d: int
  hour: int
  minute: int
  second: int
  fraction: float
  weekday: int  # 0 is Sunday


def _normalized(value: float) -> float:
  """SSF_normalize_xl_unsafe: the first 15 significant digits, cut rather than rounded."""
  text = _to_precision(value, 16)
  mantissa, _, exponent = text.partition("e")
  if "." in mantissa:
    mantissa = mantissa[: 17 if mantissa.startswith("0.") else 16]
  else:
    mantissa = mantissa[:15] + "0" * (len(mantissa) - 15)
  return float(f"{mantissa}e{exponent}" if exponent else mantissa)


def parse_date_code(value: float, *, date1904: bool = False) -> DateParts | None:
  """SSF.parse_date_code: a date serial's calendar parts (1900 system, with Excel's own 1900-02-29), or None for a
  number no date has."""
  if value > 2958465 or value < 0:
    return None
  value = _normalized(value)
  day = int(value)
  time = math.floor(86400 * (value - day))
  fraction = 86400 * (value - day) - time
  if abs(fraction) < 1e-6:
    fraction = 0.0
  serial = day + 1462 if date1904 else day
  if fraction > 0.9999:
    fraction = 0.0
    time += 1
    if time == 86400:
      time = 0
      serial += 1
      day += 1
  if serial == 60:
    y, m, d, weekday = 1900, 2, 29, 3
  elif serial == 0:
    y, m, d, weekday = 1900, 1, 0, 6
  else:
    real = datetime.date(1900, 1, 1) + datetime.timedelta(days=(serial - 1 if serial > 60 else serial) - 1)
    y, m, d = real.year, real.month, real.day
    weekday = (real.weekday() + 1) % 7
    if serial < 60:
      weekday = (weekday + 6) % 7
  return DateParts(day, y, m, d, time // 3600, time // 60 % 60, time % 60, fraction, weekday)


def _write_date(kind: str, fmt: str, val: DateParts, decimals: int) -> str:
  size = len(fmt)
  if kind in "yb":
    year = val.y + 543 if kind == "b" else val.y
    return f"{year % 100:02d}" if size <= 2 else f"{year % 10000:04d}"
  if kind == "e":
    return str(val.y)
  if kind == "m" and size > 2:
    name = _MONTHS[val.m - 1]
    return {3: name[:3], 5: name[0]}.get(size, name)
  if kind == "d" and size > 2:
    return _DAYS[val.weekday][:3] if size == 3 else _DAYS[val.weekday]
  if kind in "mdhHM":
    if size > 2:
      raise FormatError(f"bad format: {fmt}")
    number = {"m": val.m, "d": val.d, "h": 1 + (val.hour + 11) % 12, "H": val.hour, "M": val.minute}[kind]
    return str(number).zfill(size)
  if kind == "s":
    return _write_seconds(fmt, val, decimals)
  # Elapsed time: [h], [mm], [ss].
  hours = val.day_number * 24 + val.hour
  if fmt in ("[h]", "[hh]"):
    elapsed = hours
  elif fmt in ("[m]", "[mm]"):
    elapsed = hours * 60 + val.minute
  elif fmt in ("[s]", "[ss]"):
    elapsed = (hours * 60 + val.minute) * 60 + (int(_round(val.second + val.fraction)) if decimals == 0 else val.second)
  else:
    raise FormatError(f"bad abstime format: {fmt}")
  return str(elapsed).zfill(1 if size == 3 else 2)


def _write_seconds(fmt: str, val: DateParts, decimals: int) -> str:
  if fmt not in ("s", "ss", ".0", ".00", ".000"):
    raise FormatError(f"bad second format: {fmt}")
  if val.fraction == 0 and fmt in ("s", "ss"):
    return str(val.second).zfill(len(fmt))
  scale = {0: 1, 1: 10, 2: 100, 3: 1000}.get(decimals, 100)
  seconds = int(_round(scale * (val.second + val.fraction)))
  if seconds >= 60 * scale:
    seconds = 0
  if fmt == "s":
    return "0" if seconds == 0 else _js(seconds / scale)
  text = str(seconds).zfill(2 + decimals)
  return text[:2] if fmt == "ss" else "." + text[2 : 2 + len(fmt) - 1]


# ── Numbers ──────────────────────────────────────────────────────────────────────────────────────────────────────

_TRAILING_ZEROS = re.compile(r"(?:\.0*|(\.\d*[1-9])0+)\Z")
_MANTISSA_ZEROS = re.compile(r"(?:\.0*|(\.\d*[1-9])0+)[Ee]")
_ONE_DIGIT_EXPONENT = re.compile(r"(E[+-])(\d)\Z")


def _strip_decimal(text: str) -> str:
  return _TRAILING_ZEROS.sub(lambda m: m.group(1) or "", text, count=1) if "." in text else text


def general_number(value: float) -> str:
  """SSF_general_num: a number in the General format, at most 11 characters wide."""
  if not math.isfinite(value):
    return "#NUM!" if math.isnan(value) else "#DIV/0!"
  if value == 0:
    return "0"
  size = _log10_floor(value)
  width = 12 if value < 0 else 11
  if -4 <= size <= -1:
    text = _to_precision(value, 10 + size)
  elif abs(size) <= 9:
    text = _strip_decimal(_to_fixed(value, 12))
    if len(text) > width:
      text = _to_precision(value, 10)
    if len(text) > width:
      text = _to_exponential(value, 5)
  elif size == 10:
    text = _to_fixed(value, 10)[:12]
  else:
    text = _strip_decimal(_to_fixed(value, 11))
    if len(text) > width or text in ("0", "-0"):
      text = _to_precision(value, 6)
  text = text.upper()
  if "E" in text:
    text = _ONE_DIGIT_EXPONENT.sub(r"\g<1>0\2", _MANTISSA_ZEROS.sub(lambda m: (m.group(1) or "") + "E", text, count=1), count=1)
  return _strip_decimal(text)


def _general(value: float) -> str:
  return _js(value) if _is_int32(value) else general_number(value)


def _commaify(text: str) -> str:
  if len(text) <= 3:
    return text
  head = len(text) % 3
  parts = [text[:head]] if head else []
  return ",".join(parts + [text[i : i + 3] for i in range(head, len(text), 3)])


def _hashq(fmt: str) -> str:
  return "".join({"#": "", "?": " "}.get(char, char) for char in fmt)


def _rounded(value: float, digits: int) -> str:
  scale = math.pow(10, digits)
  return _js(_round(value * scale) / scale)


def _fraction_digits(value: float, digits: int) -> tuple[int, int]:
  """The value's decimals as an integer of `digits` places, and what rounding them carries into its integer part."""
  scaled = _js(_round((value - math.floor(value)) * math.pow(10, digits)))
  return (0, 1) if digits < len(scaled) else (int(scaled), 0)


def _pad_rounded(value: float, width: int) -> str:
  return _js(_round(value)).rjust(width, "0")


def _fraction(value: float, limit: int, *, mixed: bool) -> tuple[int, int, int]:
  """SSF_frac: the value as a fraction whose denominator is at most `limit`: (whole, numerator, denominator)."""
  sign = -1 if value < 0 else 1
  rest = value * sign
  p2, p1, p = 0, 1, 0
  q2, q1, q = 1, 0, 0
  while q1 < limit:
    whole = math.floor(rest)
    p, q = whole * p1 + p2, whole * q1 + q2
    if rest - whole < 0.00000005:
      break
    rest = 1 / (rest - whole)
    p2, p1, q2, q1 = p1, p, q1, q
  if q > limit:
    p, q = (p2, q2) if q1 > limit else (p1, q1)
  if not mixed:
    return 0, sign * p, q
  whole = math.floor(sign * p / q)
  return whole, sign * p - whole * q, q


_CLOSE_PAREN = re.compile(r"\)[^)]*[0#]")
_FIXED_DENOMINATOR = re.compile(r"# (\?+)( ?)/( ?)(\d+)")
_DECIMALS_ONLY = re.compile(r"#*0*\.([0#]+)")
_DASHED = re.compile(r"([0#]+)(\\?-([0#]+))+")
_PHONE = re.compile(r"\(###\) ###\\?-####")
_FRACTION = re.compile(r"([#0?]+)( ?)/( ?)([#0?]+)")
_MIXED_FRACTION = re.compile(r"# ([#0?]+)( ?)/( ?)([#0?]+)")


def _write_exponent(fmt: str, value: float) -> str:
  digits = fmt.find("E") - fmt.find(".") - 1
  if re.fullmatch(r"#+0.0E\+0", fmt):
    if value == 0:
      return "0.0E+0"
    if value < 0:
      return "-" + _write_exponent(fmt, -value)
    period = fmt.find(".")
    if period == -1:
      period = fmt.find("E")
    size = _log10_floor(value)
    shift = size % period
    text = _to_precision(value / math.pow(10, shift), digits + 1 + (period + shift) % period)
    if "e" not in text:
      if "." not in text:
        text = f"{text[0]}.{text[1:]}E+{size - len(text) + shift}"
      else:
        text += f"E+{size - shift}"
      while text.startswith("0.") and not _is_int32(value):
        text = f"0{text[2 : 2 + period]}.{text[2 + period :]}"
        text = re.sub(r"\A0+\.", "0.", re.sub(r"\A0+([1-9])", r"\1", text, count=1), count=1)
      text = text.replace("+-", "-", 1)
    moved = (period + shift) % period
    text = re.sub(r"\A([+-]?)(\d*)\.(\d*)[Ee]", lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)[:moved]}.{m.group(3)[shift:]}E", text, count=1)
  else:
    text = _to_exponential(value, max(digits, 0))
  if fmt.endswith("E+00") and re.search(r"e[+-]\d\Z", text):
    text = text[:-1] + "0" + text[-1]
  if "E-" in fmt:
    text = text.replace("e+", "e", 1)
  return text.replace("e", "E", 1)


def _write_number(kind: str, fmt: str, value: float) -> str:
  """write_num: one run of number placeholders. A whole number skips the rounding a fraction needs."""
  whole = _is_int32(value)
  text = _js(value)

  def again(other: str, number: float = value) -> str:
    return _write_number(kind, other, number)

  if kind.startswith("(") and not _CLOSE_PAREN.search(fmt):
    inner = re.sub(r"\)", "", re.sub(r" \)", "", re.sub(r"\( *", "", fmt, count=1), count=1), count=1)
    return _write_number("n", inner, value) if value >= 0 else f"({_write_number('n', inner, -value)})"
  if fmt.endswith(","):
    cut = len(fmt) - 1
    while fmt[cut - 1 : cut] == ",":
      cut -= 1
    return again(fmt[:cut], value / math.pow(10, 3 * (len(fmt) - cut)))
  if "%" in fmt:
    percents = fmt.count("%")
    return again(fmt.replace("%", ""), value * math.pow(10, 2 * percents)) + "%" * percents
  if "E" in fmt:
    return _write_exponent(fmt, value)
  if fmt.startswith("$"):
    return "$" + again(fmt[2 if fmt[1:2] == " " else 1 :])

  size, sign = abs(value), "-" if value < 0 else ""
  if re.fullmatch(r"00+", fmt):
    return sign + _pad_rounded(size, len(fmt))
  if re.fullmatch(r"[#?]+", fmt):
    shown = _js(_round(value))
    shown = "" if shown == "0" else shown
    return shown if len(shown) > len(fmt) else _hashq(fmt[: len(fmt) - len(shown)]) + shown
  if match := _FIXED_DENOMINATOR.search(fmt):
    return _write_fixed_denominator(match, size, sign, whole=whole)
  if re.fullmatch(r"#+0+", fmt):
    return sign + _pad_rounded(size, len(fmt) - fmt.index("0"))
  if match := _DECIMALS_ONLY.match(fmt):
    places = _hashq(match.group(1))
    shown = text if whole else _rounded(value, len(match.group(1)))
    if "." not in shown:
      shown += "." + places
    integer, decimals = shown.split(".")
    shown = f"{integer}.{decimals.ljust(len(places), '0')}"
    return shown if "0." in fmt else re.sub(r"\A0\.", ".", shown)
  fmt = re.sub(r"\A#+([0.])", r"\1", fmt)
  if match := re.fullmatch(r"(0*)\.(#*)", fmt):
    shown = _js(size) if whole else _rounded(size, len(match.group(2)))
    shown = shown if "." in shown else shown + "."
    return sign + (shown if match.group(1) else re.sub(r"\A0\.", ".", shown))
  if re.fullmatch(r"#{1,3},##0\.?", fmt):
    return sign + _commaify(_js(_round(size)))
  if match := re.fullmatch(r"#,##0\.([#0]*0)", fmt):
    if value < 0:
      return "-" + again(fmt, -value)
    places = len(match.group(1))
    decimals, carried = _fraction_digits(value, places)
    return f"{_commaify(_js(float(math.floor(value) + carried)))}.{str(decimals).zfill(places)}"
  if re.match(r"#,#*,#0", fmt):
    return again(re.sub(r"\A#,#*,", "", fmt))
  if _DASHED.fullmatch(fmt):
    digits = list(again(re.sub(r"[\\-]", "", fmt)))
    return "".join(reversed([(digits.pop() if digits else "0" if c == "0" else "") if c in "0#" else c for c in reversed(fmt.replace("\\", ""))]))
  if _PHONE.search(fmt):
    shown = again("##########")
    return f"({shown[:3]}) {shown[3:6]}-{shown[6:]}"
  if match := _FRACTION.match(fmt):
    limit = min(len(match.group(4)), 7)
    _, numerator, denominator = _fraction(size, 10**limit - 1, mixed=False)
    top = _write_number("n", match.group(1), float(numerator))
    top = top[:-1] + "0" if top.endswith(" ") else top
    bottom = str(denominator).ljust(limit)
    if len(bottom) < len(match.group(4)):
      bottom = _hashq(match.group(4)[len(match.group(4)) - len(bottom) :]) + bottom
    return f"{sign}{top}{match.group(2)}/{match.group(3)}{bottom}"
  if match := _MIXED_FRACTION.match(fmt):
    limit = min(max(len(match.group(1)), len(match.group(4))), 7)
    integer, numerator, denominator = _fraction(size, 10**limit - 1, mixed=True)
    before, after = match.group(2), match.group(3)
    part = f"{str(numerator).rjust(limit)}{before}/{after}{str(denominator).ljust(limit)}" if numerator else " " * (2 * limit + 1 + len(before) + len(after))
    return f"{sign}{_js(float(integer)) if integer else '' if numerator else '0'} {part}"
  if re.fullmatch(r"[#0?]+", fmt):
    shown = _js(_round(value))
    return shown if len(fmt) <= len(shown) else _hashq(fmt[: len(fmt) - len(shown)]) + shown
  if match := re.fullmatch(r"([#0?]+)\.([#0]+)", fmt):
    shown = re.sub(r"([^0])0+\Z", r"\1", _to_fixed(value, min(len(match.group(2)), 10)))
    left = fmt.index(".") - shown.index(".")
    right = len(fmt) - len(shown) - left
    return _hashq(fmt[: max(left, 0)] + shown + (fmt[len(fmt) - right :] if right > 0 else ""))
  if match := re.fullmatch(r"00,000\.([#0]*0)", fmt):
    if value < 0:
      return "-" + again(fmt, -value)
    places = len(match.group(1))
    integer_text = _js(value) if whole else _js(float(math.floor(value)))
    shown = re.sub(r"\A\d,\d{3}\Z", lambda m: "0" + m.group(0), _commaify(integer_text))
    shown = re.sub(r"\A\d*\Z", lambda m: "00," + m.group(0).rjust(3, "0"), shown)
    return f"{shown}.{str(_fraction_digits(value, places)[0]).zfill(places)}"
  if fmt in ("###,###", "##,###", "#,###"):
    shown = _commaify(_js(_round(size)))
    return "" if shown == "0" else sign + shown
  if fmt in ("###,###.00", "#,###.00"):
    return re.sub(r"\A0\.", ".", again("#,##0.00"))
  if fmt == "###,##0.00":
    return again("#,##0.00")
  if whole and re.search(r"\.[0#?]*\Z", fmt):
    dot = fmt.rindex(".")
    return again(fmt[:dot]) + _hashq(fmt[dot:])
  raise FormatError(f"unsupported format |{fmt}|")


def _write_fixed_denominator(match: re.Match[str], size: float, sign: str, *, whole: bool) -> str:
  before, after, bottom = match.group(1), match.group(3), match.group(4)
  if whole:
    return f"{sign}{'' if size == 0 else _js(size)}{' ' * (len(before) + 2 + len(bottom))}"
  denominator = int(bottom)
  total = int(_round(size * denominator))
  integer, numerator = divmod(total, denominator)
  if numerator:
    part = f"{str(numerator).rjust(len(before))}{match.group(2)}/{after}{str(denominator).rjust(len(bottom), '0')}"
  else:
    part = " " * (len(before) + 1 + len(bottom))
  return f"{sign}{_js(float(integer)) if integer else ''} {part}"


# ── Formats ──────────────────────────────────────────────────────────────────────────────────────────────────────

_ELAPSED = re.compile(r"\[[HhMmSs]*\]")
_NUMBER_CHARS = "0#?.,E+-%"
_LITERALS = ",$-+/():!^&'~{}<>=€acfijklopqrtuvwxzP"


def _is_general(fmt: str, at: int = 0) -> bool:
  return fmt[at : at + 7].lower() == "general"


def _bracket(fmt: str, at: int) -> tuple[str, int]:
  end = fmt.find("]", at)
  if end == -1:
    return fmt[at:], len(fmt)
  return fmt[at : end + 1], end + 1


def is_date_format(fmt: str) -> bool:
  """SSF.is_date: whether a number format shows a date or a time."""
  i = 0
  while i < len(fmt):
    char = fmt[i]
    if char == "G":
      i += 7 if _is_general(fmt, i) else 1
    elif char == '"':
      end = fmt.find('"', i + 1)
      i = len(fmt) if end == -1 else end + 1
    elif char in "\\_":
      i += 2
    elif char in "BbMDYHSEmdyhseg":
      if char not in "Bb":
        return True
      if char == "B" or char == "b":
        return True
    elif char in "Aa":
      if fmt[i : i + 3].upper() == "A/P" or fmt[i : i + 5].upper() == "AM/PM":
        return True
      i += 1
    elif char == "[":
      block, i = _bracket(fmt, i)
      if _ELAPSED.search(block):
        return True
    elif char in ".0#":
      i += 1
      while i < len(fmt) and (fmt[i] in _NUMBER_CHARS or (fmt[i] == "\\" and fmt[i + 1 : i + 2] == "-" and fmt[i + 2 : i + 3] in ("0", "#"))):
        i += 1
    elif char == "*":
      i += 1
      if fmt[i : i + 1] in (" ", "*"):
        i += 1
    else:
      i += 1
  return False


@dataclass(slots=True)
class _Token:
  t: str
  v: str


class _Evaluation:
  """eval_fmt for a number: the format's tokens, and the date the value is once a date token asks for it."""

  def __init__(self, fmt: str, value: float, sections: int, *, date1904: bool) -> None:
    self.fmt = fmt
    self.value = value
    self.sections = sections
    self.date1904 = date1904
    self.date: DateParts | None = None
    self.hour = "H"
    self.tokens: list[_Token] = []

  def _dated(self) -> DateParts | None:
    if self.date is None:
      self.date = parse_date_code(self.value, date1904=self.date1904)
    return self.date

  def run(self) -> str:
    if not self._tokenize():
      return ""
    self._round_time()
    return self._render()

  def _tokenize(self) -> bool:
    """The format as tokens; False when a value no date has meets a date token (SheetJS then shows nothing)."""
    fmt, out = self.fmt, self.tokens
    i, last = 0, "t"
    while i < len(fmt):
      char = fmt[i]
      if char == "G":
        if not _is_general(fmt, i):
          raise FormatError(f"unrecognized character {char} in {fmt}")
        out.append(_Token("G", GENERAL))
        i += 7
      elif char == '"':
        end = fmt.find('"', i + 1)
        end = len(fmt) if end == -1 else end
        out.append(_Token("t", fmt[i + 1 : end]))
        i = end + 1
      elif char == "\\":
        literal = fmt[i + 1 : i + 2]
        out.append(_Token(literal if literal in ("(", ")") else "t", literal))
        i += 2
      elif char == "_":
        out.append(_Token("t", " "))
        i += 2
      elif char == "@":
        out.append(_Token("T", _js(self.value)))
        i += 1
      elif char in "Bb" and fmt[i + 1 : i + 2] in ("1", "2"):
        if self._dated() is None:
          return False
        out.append(_Token("X", fmt[i : i + 2]))
        last = char
        i += 2
      elif char in "BbMDYHSEmdyhseg":
        kind = char.lower()
        if self.value < 0 or self._dated() is None:
          return False
        start = i
        while i < len(fmt) and fmt[i].lower() == kind:
          i += 1
        run = kind * (i - start)
        if kind == "m" and last.lower() == "h":
          kind = "M"
        if kind == "h":
          kind = self.hour
        out.append(_Token(kind, run))
        last = kind
      elif char in "Aa":
        self._dated()
        size = 3 if fmt[i : i + 3].upper() == "A/P" else 5 if fmt[i : i + 5].upper() == "AM/PM" else 0
        if not size:
          out.append(_Token("t", char))
          i += 1
        else:
          if self.date is None:
            return False
          afternoon = self.date.hour >= 12
          out.append(_Token("T", (fmt[i + 2] if afternoon else char) if size == 3 else ("PM" if afternoon else "AM")))
          self.hour = "h"
          i += size
        last = char
      elif char == "[":
        block, i = _bracket(fmt, i)
        if not block.endswith("]"):
          raise FormatError(f"unterminated [ block: |{block}|")
        if _ELAPSED.search(block):
          if self._dated() is None:
            return False
          out.append(_Token("Z", block.lower()))
          last = block[1]
        elif "$" in block:
          symbol = re.search(r"\$([^-\[\]]*)", block)
          if not is_date_format(fmt):
            out.append(_Token("t", (symbol.group(1) if symbol else "") or "$"))
      elif char == "." and self.date is not None:
        start = i
        i += 1
        while fmt[i : i + 1] == "0":
          i += 1
        out.append(_Token("s", fmt[start:i]))
      elif char in ".0#":
        start = i
        i += 1
        while i < len(fmt) and fmt[i] in _NUMBER_CHARS:
          i += 1
        out.append(_Token("n", fmt[start:i]))
      elif char == "?":
        start = i
        while fmt[i : i + 1] == "?":
          i += 1
        out.append(_Token("?", fmt[start:i]))
        last = char
      elif char == "*":
        i += 1
        if fmt[i : i + 1] in (" ", "*"):
          i += 1
      elif char in "()":
        out.append(_Token("t" if self.sections == 1 else char, char))
        i += 1
      elif char in "123456789":
        start = i
        while i < len(fmt) and fmt[i] in "0123456789":
          i += 1
        out.append(_Token("D", fmt[start:i]))
      elif char == " ":
        out.append(_Token(" ", " "))
        i += 1
      else:
        if char not in _LITERALS:
          raise FormatError(f"unrecognized character {char} in {fmt}")
        out.append(_Token("t", char))
        i += 1
    return True

  def _round_time(self) -> None:
    """Settle which m is a minute, then round the time to the smallest part the format shows."""
    smallest, self.decimals, last = 0, 0, "t"
    for token in reversed(self.tokens):
      if token.t in ("h", "H"):
        token.t = self.hour
        last = "h"
        smallest = max(smallest, 1)
      elif token.t == "s":
        if token.v.startswith("."):
          self.decimals = max(self.decimals, len(token.v) - 1)
          smallest = 4
        smallest = max(smallest, 3)
        last = "s"
      elif token.t in ("d", "y", "e", "M"):
        last = token.t
        if token.t == "M":
          smallest = max(smallest, 2)
      elif token.t == "m" and last == "s":
        token.t = "M"
        smallest = max(smallest, 2)
      elif token.t == "Z":
        smallest = max(smallest, 1 if "h" in token.v else 2 if "m" in token.v else 3 if "s" in token.v else 0)
    date = self.date
    if smallest == 0 or date is None:
      return
    if smallest == 4:
      if self.decimals in (1, 2, 3):
        scale = 10**self.decimals
        date.fraction = _round(date.fraction * scale) / scale
      over = date.fraction >= 1
    else:
      over = date.fraction >= 0.5
    if over:
      date.fraction = 0.0
      date.second += 1
    if date.second >= 60:
      date.second = 0
      date.minute += 1
    if date.minute >= 60:
      date.minute = 0
      date.hour += 1
    if date.hour >= 24:
      following = parse_date_code(date.day_number + 1)
      if following is not None:
        following.fraction, following.second, following.minute, following.hour = date.fraction, date.second, date.minute, 0
        self.date = following

  def _render(self) -> str:
    out = self.tokens
    pattern = ""
    i = 0
    while i < len(out):
      token = out[i]
      if token.t == "X":
        token.v, token.t = "", ";"
      elif token.t in "dmyhHMsebZ":
        assert self.date is not None
        token.v, token.t = _write_date(token.t, token.v, self.date, self.decimals), "t"
      elif token.t in "n?":
        j = i + 1
        while j < len(out) and self._continues(j):
          token.v += out[j].v
          out[j] = _Token(";", "")
          j += 1
        pattern += token.v
        i = j - 1
      elif token.t == "G":
        token.v, token.t = _general(self.value), "t"
      i += 1
    if pattern:
      self._place(pattern)
    for i, token in enumerate(out):
      if token.t in "n?":
        value = -self.value if self.sections > 1 and self.value < 0 and i > 0 and out[i - 1].v == "-" else self.value
        token.v, token.t = _write_number(token.t, token.v, value), "t"
    return "".join(token.v for token in out)

  def _continues(self, j: int) -> bool:
    """Whether the token at `j` belongs to the run of number placeholders before it (a fraction's parts)."""
    out, token = self.tokens, self.tokens[j]
    after = out[j + 1] if j + 1 < len(out) else None
    if token.t in "?D":
      return True
    if token.t in " t" and after is not None and (after.t == "?" or (after.t == "t" and after.v == "/")):
      return True
    return token.t == "t" and (token.v == "/" or (token.v == " " and after is not None and after.t == "?"))

  def _place(self, pattern: str) -> None:
    """The number written once over all its placeholders, then dealt back to them around the literals between."""
    out = self.tokens
    value = -self.value if self.value < 0 and self.sections > 1 else self.value
    text = _write_number("n", pattern, value)
    if value < 0 and out[0].t == "t":
      text = text[1:]
      out[0].v = "-" + out[0].v
    if "E" in text:
      return
    point = next((i for i, token in enumerate(out) if token.t != "t" and "." in token.v), len(out))
    first = len(out)
    if point == len(out):
      at = len(text) - 1
      for i in range(len(out) - 1, -1, -1):
        token = out[i]
        if token.t not in "n?":
          continue
        if at >= len(token.v) - 1:
          at -= len(token.v)
          token.v = text[at + 1 : at + 1 + len(token.v)]
        elif at < 0:
          token.v = ""
        else:
          token.v, at = text[: at + 1], -1
        token.t = "t"
        first = i
      if at >= 0 and first < len(out):
        out[first].v = text[: at + 1] + out[first].v
      return
    at = text.find(".") - 1
    for i in range(point, -1, -1):
      token = out[i]
      if token.t not in "n?":
        continue
      j = token.v.index(".") - 1 if i == point and "." in token.v else len(token.v) - 1
      placed = token.v[j + 1 :]
      for char in reversed(token.v[: j + 1]):
        if at >= 0 and char in "0#":
          placed = text[at] + placed
          at -= 1
      token.v, token.t = placed, "t"
      first = i
    if at >= 0 and first < len(out):
      out[first].v = text[: at + 1] + out[first].v
    at = text.find(".") + 1
    for i in range(point, len(out)):
      token = out[i]
      if token.t not in "n?(" and i != point:
        continue
      j = token.v.index(".") + 1 if i == point and "." in token.v else 0
      room = len(token.v) - j
      token.v, token.t = token.v[:j] + text[at : at + room], "t"
      at += room


_CONDITION = re.compile(r"\[(=|>[=]?|<[>=]?)(-?\d+(?:\.\d*)?)\]")
_COMPARE: Final[dict[str, Callable[[float, float], bool]]] = {
  "=": lambda a, b: a == b,
  ">": lambda a, b: a > b,
  "<": lambda a, b: a < b,
  "<>": lambda a, b: a != b,
  ">=": lambda a, b: a >= b,
  "<=": lambda a, b: a <= b,
}


def _split(fmt: str) -> list[str]:
  """SSF_split_fmt: the format's sections (positive; negative; zero; text)."""
  sections, start, i, quoted = [], 0, 0, False
  while i < len(fmt):
    if fmt[i] == '"':
      quoted = not quoted
    elif fmt[i] in "_*\\":
      i += 1
    elif fmt[i] == ";":
      sections.append(fmt[start:i])
      start = i + 1
    i += 1
  sections.append(fmt[start:])
  if quoted:
    raise FormatError(f"Format |{fmt}| unterminated string")
  if len(sections) > 4:
    raise FormatError(f"cannot find right format for |{fmt}|")
  return sections


def _section_for(fmt: str, value: float) -> tuple[int, str]:
  """choose_fmt for a number: how many sections the format has, and the one the value takes."""
  sections = _split(fmt)
  count = len(sections)
  has_text = "@" in sections[-1]
  size = count - 1 if count < 4 and has_text else count
  if count == 1:
    numeric = [GENERAL] * 3 if has_text else sections * 3
  elif count == 2:
    numeric = [sections[0]] * 3 if has_text else [sections[0], sections[1], sections[0]]
  elif count == 3 and has_text:
    numeric = [sections[0], sections[1], sections[0]]
  else:
    numeric = sections[:3]
  if any(re.search(r"\[[=<>]", section) for section in numeric[:2]):
    conditions = [_CONDITION.search(section) for section in numeric[:2]]
    for section, condition in zip(numeric, conditions, strict=False):
      if condition and _COMPARE[condition.group(1)](value, float(condition.group(2))):
        return size, section
    return size, numeric[2 if all(conditions) else 1]
  return size, numeric[0 if value > 0 else 1 if value < 0 else 2]


def format_number(fmt: str, value: float, *, date1904: bool = False) -> str:
  """SSF.format of a number under a format code. FormatError where SheetJS throws."""
  if _is_general(fmt):
    return _general(value)
  sections, section = _section_for(fmt, value)
  if _is_general(section):
    return _general(value)
  if not math.isfinite(value) and "0" in section:
    return "#NUM!" if math.isnan(value) else "#DIV/0!"
  return _Evaluation(section, value, sections, date1904=date1904).run()


def format_text(fmt: str, value: str) -> str:
  """SSF.format of a text cell: the text itself, unless the format's text section adds to it."""
  if _is_general(fmt):
    return value
  sections = _split(fmt)
  section = sections[-1] if len(sections) == 4 or "@" in sections[-1] else "@"
  if section == "@" or not value:
    return value
  if "0" in section:
    return "#NUM!"
  evaluation = _Evaluation(section, 0.0, 4, date1904=False)
  if not evaluation._tokenize():
    return ""
  return "".join(value if token.t == "T" else token.v for token in evaluation.tokens)
