"""Display formatters from src/lib/utils.ts (formatCurrency, formatDate and getCompanyDisplayName ported early by
platform.api.03 for the mail templates; formatDateTime, formatAmount, formatWholeKr, formatDateLong, swedishToday,
formatOrgNumber and utcDateStamp by platform.api.06; formatKronor and formatRowAmount by platform.delta.07), plus the
`Intl.NumberFormat` decimal output they are built on.

f55bc8614 removed formatOrgNumber and utcDateStamp from utils.ts. Their ports stay while invoicing and tenancy code at
the previous pin still calls them (FOLLOWUPS); their parity fixtures are the b0b481b9d recordings.

Pinned against Node by tests/parity/platform/test_parity_intl.py:

- Intl rounds the double's shortest round-trip digits (what `String(x)` prints) half away from zero
  (ECMA-402 `halfExpand`): 1.005 is "1,01", 2.675 is "2,68".
- sv-SE groups with U+00A0 every three digits and uses ',' for decimals and U+2212 for the minus sign; en-US groups
  with ',' and uses '.' and '-'. A negative that rounds to zero keeps its sign ("−0").
- sv-SE currency style puts the symbol after the number, separated by U+00A0; the symbols are CLDR's sv names
  (kr, €, US$, Nkr, Dkr, ...), any other well-formed code is printed as itself.
"""

import math
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Context, Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.currency import currency_utils
from api.money import round_ore_double, to_double

type NumberLocale = Literal["sv-SE", "en-US"]

_NBSP = "\xa0"
_SEPARATORS: dict[str, tuple[str, str, str]] = {
  # group, decimal, minus
  "sv-SE": (_NBSP, ",", "−"),
  "en-US": (",", ".", "-"),
}

# Intl.NumberFormat('sv-SE', {style: 'currency'}) symbols that differ from the ISO code (Node 26, CLDR 47).
SV_CURRENCY_SYMBOLS: dict[str, str] = {
  "BBD": "Bds$",
  "BMD": "BM$",
  "BRL": "BR$",
  "BSD": "BS$",
  "BZD": "BZ$",
  "CAD": "CA$",
  "DKK": "Dkr",
  "DOP": "RD$",
  "EGP": "EG£",
  "EUR": "€",
  "ILS": "₪",
  "ISK": "Ikr",
  "JMD": "JM$",
  "MXN": "MX$",
  "NOK": "Nkr",
  "SEK": "kr",
  "USD": "US$",
  "XAF": "FCFA",
  "XCD": "EC$",
  "XOF": "F\u202fCFA",
  "XPF": "CFPF",
}

_CURRENCY_CODE = re.compile(r"[A-Za-z]{3}")
# Enough digits for every double's integer part (1.8e308) plus the fraction.
_WIDE = Context(prec=400)


def _as_double(amount: Any) -> float:
  if isinstance(amount, bool):
    return 1.0 if amount else 0.0
  return float(amount)


def intl_decimal(
  amount: Any,
  *,
  locale: NumberLocale = "sv-SE",
  minimum_fraction_digits: int = 0,
  maximum_fraction_digits: int = 3,
  strip_if_integer: bool = False,
) -> str:
  """`new Intl.NumberFormat(locale, {minimumFractionDigits, maximumFractionDigits}).format(amount)` for the decimal
  style. `amount` is taken as the JS number it stands for (a Decimal is first made a double). `strip_if_integer` is
  `trailingZeroDisplay: 'stripIfInteger'`: no fraction at all when the rounded value is a whole number."""
  if minimum_fraction_digits > maximum_fraction_digits:
    raise ValueError("maximumFractionDigits value is out of range.")
  group, point, minus = _SEPARATORS[locale]
  x = _as_double(amount)
  if math.isnan(x):
    return "NaN"
  negative = math.copysign(1.0, x) < 0
  if math.isinf(x):
    return f"{minus if negative else ''}∞"
  digits = Decimal(repr(abs(x))).quantize(Decimal(1).scaleb(-maximum_fraction_digits), rounding=ROUND_HALF_UP, context=_WIDE)
  integer, _, fraction = f"{digits:f}".partition(".")
  fraction = fraction.rstrip("0")
  if strip_if_integer and not fraction:
    minimum_fraction_digits = 0
  if len(fraction) < minimum_fraction_digits:
    fraction = fraction.ljust(minimum_fraction_digits, "0")
  grouped = ""
  while len(integer) > 3:
    grouped = group + integer[-3:] + grouped
    integer = integer[:-3]
  grouped = integer + grouped
  text = f"{grouped}{point}{fraction}" if fraction else grouped
  return f"{minus}{text}" if negative else text


def _currency_fraction_digits(minimum_fraction_digits: int | None = None, maximum_fraction_digits: int | None = None) -> dict[str, Any]:
  """`currencyFractionDigits`: öre are shown as two digits or not at all (174.5 -> "174,50 kr", 1000 -> "1 000 kr").
  A caller that passes a minimum gets exactly what it asked for; one that passes only a maximum below 2 gets that
  maximum as the minimum too."""
  if minimum_fraction_digits is not None:
    return {"minimum_fraction_digits": minimum_fraction_digits, "maximum_fraction_digits": 2 if maximum_fraction_digits is None else maximum_fraction_digits}
  max_fd = 2 if maximum_fraction_digits is None else maximum_fraction_digits
  return {"minimum_fraction_digits": min(2, max_fd), "maximum_fraction_digits": max_fd, "strip_if_integer": True}


def format_currency(amount: Any, currency: str | None = None, *, minimum_fraction_digits: int | None = None, maximum_fraction_digits: int | None = None) -> str:
  """Money with a currency symbol, sv-SE grouping: 1234.5 -> "1 234,50 kr", 1000 -> "1 000 kr" (U+00A0 spaces).

  The currency defaults to SEK and stays sv-SE in both UI locales (a Swedish accounting convention, not a UI
  string). Pass the record's own currency whenever it has one. A falsy currency (a legacy NULL) is SEK; a value
  that is not a currency code is shown after the plain number rather than raising.
  """
  code = currency or "SEK"
  number = intl_decimal(amount, locale="sv-SE", **_currency_fraction_digits(minimum_fraction_digits, maximum_fraction_digits))
  if not _CURRENCY_CODE.fullmatch(code):
    # Intl throws RangeError on a malformed code; the TS catch prints the number and the raw value.
    return f"{number} {code}"
  upper = code.upper()
  return f"{number}{_NBSP}{SV_CURRENCY_SYMBOLS.get(upper, upper)}"


def format_kronor(amount: Any) -> str:
  """An amount in kronor with öre only when it has them: whole kronor without decimals ("12 500 kr"), otherwise both
  öre digits ("11 250,50 kr"). The collections screens and the kundförlust texts show amounts this way."""
  ore = round_ore_double(to_double(amount))
  if math.isfinite(ore) and ore == math.trunc(ore):
    return format_currency(ore, "SEK", maximum_fraction_digits=0)
  return format_currency(ore, "SEK", minimum_fraction_digits=2, maximum_fraction_digits=2)


def format_row_amount(amount: Any, currency: str | None = None) -> str:
  """An amount in a list or table row (no "kr" in rows; it stays on headlines, totals and dialogs). A SEK amount
  shows as the bare number with format_currency's digits; any other currency keeps its code, so a EUR invoice in a
  krona list is never read as kronor. A NULL currency is the legacy SEK default."""
  if not currency_utils.is_ledger_currency(currency):
    return format_currency(amount, currency)
  return intl_decimal(amount, locale="sv-SE", **_currency_fraction_digits())


# ── formatDate (date-fns parseISO + format 'yyyy-MM-dd') ─────────────────────────────────────────────────────

INVALID_DATE_PLACEHOLDER = "-"

_MS_PER_DAY = 86_400_000
_MAX_TIME = 8.64e15  # the ECMAScript Date range, in ms either side of the epoch

# date-fns' patterns verbatim, compiled with JS semantics (api.common.js_regex): `\d` is ASCII only (Python's takes
# any Unicode digit, which int() then reads), `.` stops at a line terminator and `$` is the end of input (Python's
# also matches before a final \n).
_DATE_TIME_DELIMITER = js_re(r"[T ]")
_TIME_ZONE_DELIMITER = js_re(r"[Z ]", "i")
_TIMEZONE = js_re(r"([Z+-].*)$")
_YEAR = js_re(r"^(?:(\d{4}|[+-]\d{6})|(\d{2}|[+-]\d{4})$)")
_DATE = js_re(r"^-?(?:(\d{3})|(\d{2})(?:-?(\d{2}))?|W(\d{2})(?:-?(\d{1}))?|)$")
_TIME = js_re(r"^(\d{2}(?:[.,]\d*)?)(?::?(\d{2}(?:[.,]\d*)?))?(?::?(\d{2}(?:[.,]\d*)?))?$")
_ZONE = js_re(r"^([+-])(\d{2})(?::?(\d{2}))?$")
_DAYS_IN_MONTHS = [31, None, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


def _is_leap(year: int) -> bool:
  return year % 400 == 0 or (year % 4 == 0 and year % 100 != 0)


def _days_from_civil(year: int, month: int, day: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date; `month` is 0-based and may overflow, as in
  Date.UTC(year, month, day)."""
  year += month // 12
  month %= 12
  y = year - (1 if month < 2 else 0)
  era = y // 400
  yoe = y - era * 400
  mp = (month + 10) % 12
  doy = (153 * mp + 2) // 5
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468 + day - 1


def _civil_from_days(days: int) -> tuple[int, int, int]:
  z = days + 719468
  era = z // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  day = doy - (153 * mp + 2) // 5 + 1
  month = mp + 3 if mp < 10 else mp - 9
  return yoe + era * 400 + (1 if month <= 2 else 0), month, day


def _split_date_string(value: str) -> tuple[str | None, str | None, str | None]:
  parts = _DATE_TIME_DELIMITER.split(value)
  if len(parts) > 2:
    return None, None, None
  date_string: str | None = None
  if ":" in parts[0]:
    time_string: str | None = parts[0]
  else:
    date_string = parts[0]
    time_string = parts[1] if len(parts) > 1 else None
    if _TIME_ZONE_DELIMITER.search(date_string):
      date_string = _TIME_ZONE_DELIMITER.split(value)[0]
      time_string = value[len(date_string) :]
  if not time_string:
    return date_string, None, None
  token = _TIMEZONE.search(time_string)
  if token:
    return date_string, time_string.replace(token.group(1), "", 1), token.group(1)
  return date_string, time_string, None


def _parse_date_days(date_string: str) -> int | None:
  """Days since the epoch of the date part, or None for an invalid one."""
  captures = _YEAR.match(date_string)
  if not captures:
    return None
  year_text, century_text = captures.group(1), captures.group(2)
  year = int(year_text) if year_text else int(century_text) * 100  # type: ignore[arg-type]
  rest = date_string[len(year_text or century_text or "") :]
  m = _DATE.match(rest)
  if not m:
    return None
  day_of_year = int(m.group(1)) if m.group(1) else 1
  month = (int(m.group(2)) if m.group(2) else 1) - 1
  dom = int(m.group(3)) if m.group(3) else 1
  if m.group(4):
    week = int(m.group(4))
    day_of_week = (int(m.group(5)) if m.group(5) else 1) - 1
    if not (1 <= week <= 53 and 0 <= day_of_week <= 6):
      return None
    jan4 = _days_from_civil(year, 0, 4)
    fourth_of_january_day = (jan4 + 4) % 7 or 7  # getUTCDay() || 7; 1970-01-01 was a Thursday
    return jan4 + (week - 1) * 7 + day_of_week + 1 - fourth_of_january_day
  max_day = _DAYS_IN_MONTHS[month] if 0 <= month <= 11 else None
  if not (0 <= month <= 11 and 1 <= dom <= (max_day or (29 if _is_leap(year) else 28))):
    return None
  if not 1 <= day_of_year <= (366 if _is_leap(year) else 365):
    return None
  return _days_from_civil(year, month, max(day_of_year, dom))


def _parse_time_unit(value: str | None) -> float:
  # `(value && parseFloat(value.replace(',', '.'))) || 0`; the regex only lets digits and one separator through.
  if not value:
    return 0.0
  text = value.replace(",", ".", 1)
  return float(text if not text.endswith(".") else text[:-1]) or 0.0


def _parse_time_ms(time_string: str) -> float | None:
  m = _TIME.match(time_string)
  if not m:
    return None
  hours, minutes, seconds = _parse_time_unit(m.group(1)), _parse_time_unit(m.group(2)), _parse_time_unit(m.group(3))
  if hours == 24:
    if not (minutes == 0 and seconds == 0):
      return None
  elif not (0 <= seconds < 60 and 0 <= minutes < 60 and 0 <= hours < 25):
    return None
  return hours * 3_600_000 + minutes * 60_000 + seconds * 1000


def _parse_timezone_ms(timezone_string: str) -> float | None:
  if timezone_string == "Z":
    return 0.0
  m = _ZONE.match(timezone_string)
  if not m:
    return 0.0
  sign = -1 if m.group(1) == "+" else 1
  hours = int(m.group(2))
  minutes = int(m.group(3)) if m.group(3) else 0
  if not 0 <= minutes <= 59:
    return None
  return sign * (hours * 3_600_000 + minutes * 60_000)


def parse_iso_epoch_ms(value: str) -> int | None:
  """date-fns parseISO (additionalDigits 2) as epoch milliseconds, the process zone being UTC (so a zoneless value
  is read as UTC); None for an Invalid Date."""
  date_string, time_string, timezone_string = _split_date_string(value)
  if not date_string:
    return None
  days = _parse_date_days(date_string)
  if days is None:
    return None
  timestamp = days * _MS_PER_DAY
  if abs(timestamp) > _MAX_TIME:
    return None
  time = 0.0
  if time_string:
    parsed_time = _parse_time_ms(time_string)
    if parsed_time is None:
      return None
    time = parsed_time
  offset = 0.0
  if timezone_string:
    parsed_offset = _parse_timezone_ms(timezone_string)
    if parsed_offset is None:
      return None
    offset = parsed_offset
  total = timestamp + time + offset
  if abs(total) > _MAX_TIME:
    return None
  return math.trunc(total)  # TimeClip


def _format_ymd(year: int, month: int, day: int) -> str:
  # date-fns 'yyyy' prints the era year: year 0 is 1 (BC), year -1 is 2.
  shown = year if year > 0 else 1 - year
  return f"{shown:04d}-{month:02d}-{day:02d}"


def format_date(value: date | datetime | str | None) -> str:
  """`yyyy-MM-dd` of a date or an ISO string ("-" for a malformed one, never raising).

  A bare 'yyyy-MM-dd' is that calendar day; a timestamp with a zone is shown in the process zone, which is UTC on
  the server (as Accounted's Vercel functions ran). An aware datetime is converted to UTC likewise.
  """
  if isinstance(value, datetime):
    if value.tzinfo is not None:
      value = value.astimezone(UTC)
    return _format_ymd(value.year, value.month, value.day)
  if isinstance(value, date):
    return _format_ymd(value.year, value.month, value.day)
  if not isinstance(value, str):
    return INVALID_DATE_PLACEHOLDER
  ms = parse_iso_epoch_ms(value)
  if ms is None:
    return INVALID_DATE_PLACEHOLDER
  return _format_ymd(*_civil_from_days(ms // _MS_PER_DAY))


def get_company_display_name(settings: Mapping[str, Any] | None) -> str:
  """`settings.company_name?.trim() || ''`."""
  name = settings.get("company_name") if settings is not None else None
  return js_trim(name) if isinstance(name, str) else ""


# ── The rest of src/lib/utils.ts (platform.api.06) ───────────────────────────────────────────────────────────


def _epoch_ms(value: date | datetime | str | None) -> int | None:
  """The instant a utils.ts formatter reads: date-fns parseISO for a string (UTC process zone), the instant of an
  aware datetime, a naive datetime or a date as that wall-clock time in UTC. None for an Invalid Date."""
  if isinstance(value, datetime):
    aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    delta = aware - datetime(1970, 1, 1, tzinfo=UTC)
    return delta.days * _MS_PER_DAY + delta.seconds * 1000 + delta.microseconds // 1000
  if isinstance(value, date):
    return _days_from_civil(value.year, value.month - 1, value.day) * _MS_PER_DAY
  if not isinstance(value, str):
    return None
  return parse_iso_epoch_ms(value)


def format_date_time(value: date | datetime | str | None) -> str:
  """`yyyy-MM-dd HH:mm` for audit / metadata displays ("-" for a malformed value), in the process zone (UTC)."""
  ms = _epoch_ms(value)
  if ms is None:
    return INVALID_DATE_PLACEHOLDER
  day, in_day = divmod(ms, _MS_PER_DAY)
  hours, rest = divmod(in_day, 3_600_000)
  return f"{_format_ymd(*_civil_from_days(day))} {hours:02d}:{rest // 60_000:02d}"


def format_amount(amount: Any) -> str:
  """Bare amount, sv-SE grouping, exactly two decimals, no currency symbol: 1234.5 -> "1 234,50" (U+00A0)."""
  return intl_decimal(amount, locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)


def format_whole_kr(amount: Any) -> str:
  """Whole-krona amount, sv-SE grouping, rounded: 1234.56 -> "1 235". Not for statutory output (that truncates)."""
  return intl_decimal(amount, locale="sv-SE", minimum_fraction_digits=0, maximum_fraction_digits=0)


# CLDR 47 (Node 26) month: 'short' and weekday: 'long' names.
_SV_SHORT_MONTHS = ("jan.", "feb.", "mars", "apr.", "maj", "juni", "juli", "aug.", "sep.", "okt.", "nov.", "dec.")
_EN_SHORT_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_SV_WEEKDAYS = ("måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag")
_STOCKHOLM = ZoneInfo("Europe/Stockholm")


def format_date_long(value: date | datetime | str | None, locale: str = "sv") -> str:
  """Long-form date for metadata/audit contexts: "9 maj 2026" (sv, the default) or "May 9, 2026" (en); "-" for a
  malformed value. In the process zone (UTC)."""
  ms = _epoch_ms(value)
  if ms is None:
    return INVALID_DATE_PLACEHOLDER
  year, month, day = _civil_from_days(ms // _MS_PER_DAY)
  # Intl prints the era year for years before 1 (year 0 is 1 BC); date-fns parseISO only yields those for ±YYYYYY.
  shown = year if year > 0 else 1 - year
  if locale == "en":
    return f"{_EN_SHORT_MONTHS[month - 1]} {day}, {shown}"
  return f"{day} {_SV_SHORT_MONTHS[month - 1]} {shown}"


def swedish_today(now: datetime | None = None) -> str:
  """Today in Europe/Stockholm with its Swedish weekday, for the agent's system prompt: "2026-05-27 (onsdag)".
  Date granularity on purpose (the prompt prefix is cached)."""
  instant = now if now is not None else datetime.now(UTC)
  if instant.tzinfo is None:
    instant = instant.replace(tzinfo=UTC)
  local = instant.astimezone(_STOCKHOLM)
  return f"{local.year}-{local.month:02d}-{local.day:02d} ({_SV_WEEKDAYS[local.weekday()]})"


_NON_DIGIT = re.compile(r"[^0-9]")


def format_org_number(org_number: str) -> str:
  """XXXXXX-XXXX when the input holds exactly 10 digits (anything else stripped); otherwise the input unchanged."""
  cleaned = _NON_DIGIT.sub("", org_number)
  if len(cleaned) == 10:
    return f"{cleaned[:6]}-{cleaned[6:]}"
  return org_number


def utc_date_stamp(value: datetime | date) -> str:
  """UTC YYYYMMDD stamp (archive download filenames). The year is not padded, as `String(getUTCFullYear())`."""
  if isinstance(value, datetime) and value.tzinfo is not None:
    value = value.astimezone(UTC)
  return f"{value.year}{value.month:02d}{value.day:02d}"
