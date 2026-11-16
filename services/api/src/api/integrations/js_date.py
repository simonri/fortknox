"""`new Date(string)` as V8 parses it (src/date/dateparser-inl.h), for the integration validators.

V8 first reads the ES Date Time String Format (`YYYY[-MM[-DD]][THH:mm[:ss[.sss]][Z|±HH:mm]]`, `±YYYYYY` years).
Whatever is left goes to its legacy parser, which accepts the forms browsers always took: slash dates (`1/2/2099`,
`2099/01/01`), unpadded `2099-1-1`, month names (`Jan 1 2099`, `1 January 2099`), `10:30 PM`, `GMT+0200`. Date-only
ISO forms are UTC midnight; everything else without an offset is local time. Anything V8 refuses (including the
compact `20990101` that datetime.fromisoformat accepts) is an Invalid Date, here None.
"""

import math
from datetime import UTC, datetime

_MAX_SIGNIFICANT_DIGITS = 9
_MAX_TIME_MS = 8.64e15
_MAX_TIME_BEFORE_UTC_MS = _MAX_TIME_MS + 864_000_000
_MS_PER_DAY = 86_400_000

# KeywordTable: prefix (up to 3 chars), type, value.
_MONTH, _AM_PM, _TZ, _T = "month", "ampm", "tz", "t"
_KEYWORDS: list[tuple[str, str, int]] = [
  *((m, _MONTH, i + 1) for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))),
  ("am", _AM_PM, 0),
  ("pm", _AM_PM, 12),
  ("ut", _TZ, 0),
  ("utc", _TZ, 0),
  ("z", _TZ, 0),
  ("gmt", _TZ, 0),
  ("cdt", _TZ, -5),
  ("cst", _TZ, -6),
  ("edt", _TZ, -4),
  ("est", _TZ, -5),
  ("mdt", _TZ, -6),
  ("mst", _TZ, -7),
  ("pdt", _TZ, -7),
  ("pst", _TZ, -8),
  ("t", _T, 0),
]


def _is_js_whitespace(ch: str) -> bool:
  return ch in "\t\n\v\f\r \xa0     　﻿" or " " <= ch <= " "


class _Token:
  __slots__ = ("kind", "length", "value")

  # kind: "num", "sym", "ws", "word", "end", "unknown"; value: number, symbol char, or (keyword type, value)
  def __init__(self, kind: str, value: object = None, length: int = 0) -> None:
    self.kind = kind
    self.value = value
    self.length = length

  def is_number(self) -> bool:
    return self.kind == "num"

  def is_fixed(self, length: int) -> bool:
    return self.kind == "num" and self.length == length

  def is_symbol(self, ch: str) -> bool:
    return self.kind == "sym" and self.value == ch

  def is_sign(self) -> bool:
    return self.kind == "sym" and self.value in ("+", "-")

  def keyword_type(self) -> str | None:
    return self.value[0] if self.kind == "word" else None  # type: ignore[index]

  def is_keyword_z(self) -> bool:
    return self.kind == "word" and self.value == (_TZ, 0) and self.length == 1


def _lookup(word: str) -> tuple[str, int] | None:
  prefix = "".join(c.lower() if c.isascii() else c for c in word[:3])
  for key, kind, value in _KEYWORDS:
    if prefix == key and (len(word) <= 3 or kind == _MONTH):
      return kind, value
  return None


def _tokenize(text: str) -> list[_Token]:
  tokens: list[_Token] = []
  i, n = 0, len(text)
  while i < n:
    ch = text[i]
    if "0" <= ch <= "9":
      # ReadUnsignedNumeral: leading zeros skipped, then at most nine significant digits read.
      start, number = i, 0
      while i < n and text[i] == "0":
        i += 1
      digits = 0
      while i < n and "0" <= text[i] <= "9":
        if digits < _MAX_SIGNIFICANT_DIGITS:
          number = number * 10 + ord(text[i]) - 48
        digits += 1
        i += 1
      tokens.append(_Token("num", number, i - start))
    elif ch == ":" or ch == "-" or ch == "+" or ch == "." or ch == ")":
      tokens.append(_Token("sym", ch, 1))
      i += 1
    elif ch >= "A" and not _is_js_whitespace(ch):
      start = i
      while i < n and text[i] >= "A" and not _is_js_whitespace(text[i]):
        i += 1
      word = text[start:i]
      keyword = _lookup(word)
      tokens.append(_Token("word", keyword if keyword is not None else ("invalid", 0), i - start))
    elif _is_js_whitespace(ch):
      start = i
      while i < n and _is_js_whitespace(text[i]):
        i += 1
      tokens.append(_Token("ws", None, i - start))
    elif ch == "(":
      # A parenthesised comment (nesting allowed) reads as an unknown token.
      depth = 0
      while i < n:
        if text[i] == "(":
          depth += 1
        elif text[i] == ")":
          depth -= 1
          if depth == 0:
            i += 1
            break
        i += 1
      tokens.append(_Token("unknown"))
    else:
      tokens.append(_Token("unknown"))
      i += 1
  return tokens


class _Scanner:
  def __init__(self, text: str) -> None:
    self._tokens = _tokenize(text)
    self._i = 0

  def peek(self) -> _Token:
    return self._tokens[self._i] if self._i < len(self._tokens) else _Token("end")

  def next(self) -> _Token:
    token = self.peek()
    self._i += 1
    return token

  def skip_symbol(self, ch: str) -> bool:
    if self.peek().is_symbol(ch):
      self._i += 1
      return True
    return False


def _between(x: int, lo: int, hi: int) -> bool:
  return lo <= x <= hi


class _Day:
  def __init__(self) -> None:
    self.comp: list[int] = []
    self.named_month: int | None = None
    self.iso = False

  def add(self, n: int) -> bool:
    if len(self.comp) == 3:
      return False
    self.comp.append(n)
    return True

  def write(self) -> tuple[int, int, int] | None:
    if not self.comp:
      return None
    comp = self.comp + [1] * (3 - len(self.comp))  # day and month default to 1
    year = 0  # a missing year is 0 (=> 2000)
    if self.named_month is None:
      if self.iso or not _between(comp[0], 1, 31):
        year, month, day = comp
      else:
        month, day, year = comp
    else:
      month = self.named_month
      if not _between(comp[0], 1, 31):
        year, day = comp[0], comp[1]
      else:
        day, year = comp[0], comp[1]
    if not self.iso:
      if _between(year, 0, 49):
        year += 2000
      elif _between(year, 50, 99):
        year += 1900
    if not _between(month, 1, 12) or not _between(day, 1, 31):
      return None
    return year, month, day


class _Time:
  def __init__(self) -> None:
    self.comp: list[int] = []
    self.hour_offset: int | None = None

  def add(self, n: int) -> bool:
    if len(self.comp) == 4:
      return False
    self.comp.append(n)
    return True

  def add_final(self, n: int) -> bool:
    if not self.add(n):
      return False
    self.comp += [0] * (4 - len(self.comp))
    return True

  def is_expecting(self, n: int) -> bool:
    i = len(self.comp)
    return (i == 1 and _between(n, 0, 59)) or (i == 2 and _between(n, 0, 59)) or (i == 3 and _between(n, 0, 999))

  def is_empty(self) -> bool:
    return not self.comp

  def write(self) -> tuple[int, int, int, int] | None:
    hour, minute, second, ms = self.comp + [0] * (4 - len(self.comp))
    if self.hour_offset is not None:
      if not _between(hour, 0, 12):
        return None
      hour = hour % 12 + self.hour_offset
    if not (_between(hour, 0, 23) and _between(minute, 0, 59) and _between(second, 0, 59) and _between(ms, 0, 999)):
      # A 24th hour is allowed if minutes, seconds and milliseconds are 0.
      if hour != 24 or minute or second or ms:
        return None
    return hour, minute, second, ms


class _Zone:
  def __init__(self) -> None:
    self.sign: int | None = None
    self.hour: int | None = None
    self.minute: int | None = None

  def set(self, offset_hours: int) -> None:
    self.sign = -1 if offset_hours < 0 else 1
    self.hour = abs(offset_hours)
    self.minute = 0

  def is_expecting(self, n: int) -> bool:
    return self.hour is not None and self.minute is None and _between(n, 0, 59)

  def is_utc(self) -> bool:
    return self.hour == 0 and self.minute == 0

  def is_empty(self) -> bool:
    return self.hour is None

  def write(self) -> float | None:
    """The UTC offset in seconds, NaN for local time; None when invalid."""
    if self.sign is None:
      return math.nan
    total = (self.hour or 0) * 3600 + (self.minute or 0) * 60
    if total > 2**30 - 1:
      return None
    return -total if self.sign < 0 else total


def _read_ms(token: _Token) -> int:
  number, length = int(token.value), token.length  # type: ignore[call-overload]
  if length == 1:
    return number * 100
  if length == 2:
    return number * 10
  if length > 3:
    length = min(length, _MAX_SIGNIFICANT_DIGITS)
    return number // 10 ** (length - 3)
  return number


_INVALID = _Token("invalid")


def _parse_es5(scanner: _Scanner, day: _Day, time: _Time, tz: _Zone) -> _Token:
  """ParseES5DateTime: the token the legacy parser continues from, end of input when the ISO form was complete,
  or _INVALID."""
  if scanner.peek().is_sign():
    sign_token = scanner.next()
    if not scanner.peek().is_fixed(6):
      return sign_token
    year = int(scanner.next().value)  # type: ignore[call-overload]
    if sign_token.value == "-" and year == 0:
      return sign_token
    day.add(-year if sign_token.value == "-" else year)
  elif scanner.peek().is_fixed(4):
    day.add(int(scanner.next().value))  # type: ignore[call-overload]
  else:
    return scanner.next()
  if scanner.skip_symbol("-"):
    if not scanner.peek().is_fixed(2) or not _between(int(scanner.peek().value), 1, 12):  # type: ignore[call-overload]
      return scanner.next()
    day.add(int(scanner.next().value))  # type: ignore[call-overload]
    if scanner.skip_symbol("-"):
      if not scanner.peek().is_fixed(2) or not _between(int(scanner.peek().value), 1, 31):  # type: ignore[call-overload]
        return scanner.next()
      day.add(int(scanner.next().value))  # type: ignore[call-overload]
  if scanner.peek().keyword_type() != _T:
    if scanner.peek().kind != "end":
      return scanner.next()
  else:
    scanner.next()
    peek = scanner.peek()
    if not peek.is_fixed(2) or not _between(int(peek.value), 0, 24):  # type: ignore[call-overload]
      return _INVALID
    hour_is_24 = peek.value == 24
    time.add(int(scanner.next().value))  # type: ignore[call-overload]
    if not scanner.skip_symbol(":"):
      return _INVALID
    peek = scanner.peek()
    if not peek.is_fixed(2) or not _between(int(peek.value), 0, 59) or (hour_is_24 and int(peek.value) > 0):  # type: ignore[call-overload]
      return _INVALID
    time.add(int(scanner.next().value))  # type: ignore[call-overload]
    if scanner.skip_symbol(":"):
      peek = scanner.peek()
      if not peek.is_fixed(2) or not _between(int(peek.value), 0, 59) or (hour_is_24 and int(peek.value) > 0):  # type: ignore[call-overload]
        return _INVALID
      time.add(int(scanner.next().value))  # type: ignore[call-overload]
      if scanner.skip_symbol("."):
        peek = scanner.peek()
        if not peek.is_number() or (hour_is_24 and int(peek.value) > 0):  # type: ignore[call-overload]
          return _INVALID
        time.add(_read_ms(scanner.next()))
    if scanner.peek().is_keyword_z():
      scanner.next()
      tz.set(0)
    elif scanner.peek().is_sign():
      tz.sign = 1 if scanner.next().value == "+" else -1
      if scanner.peek().is_fixed(4):
        hourmin = int(scanner.next().value)  # type: ignore[call-overload]
        hour, minute = divmod(hourmin, 100)
        if not _between(hour, 0, 23) or not _between(minute, 0, 59):
          return _INVALID
        tz.hour, tz.minute = hour, minute
      else:
        peek = scanner.peek()
        if not peek.is_fixed(2) or not _between(int(peek.value), 0, 23):  # type: ignore[call-overload]
          return _INVALID
        tz.hour = int(scanner.next().value)  # type: ignore[call-overload]
        if not scanner.skip_symbol(":"):
          return _INVALID
        peek = scanner.peek()
        if not peek.is_fixed(2) or not _between(int(peek.value), 0, 59):  # type: ignore[call-overload]
          return _INVALID
        tz.minute = int(scanner.next().value)  # type: ignore[call-overload]
    if scanner.peek().kind != "end":
      return _INVALID
  # Date-only forms are UTC, date-time forms local time.
  if tz.is_empty() and time.is_empty():
    tz.set(0)
  day.iso = True
  return _Token("end")


def _parse(text: str) -> tuple[tuple[int, int, int], tuple[int, int, int, int], float] | None:
  scanner = _Scanner(text)
  day, time, tz = _Day(), _Time(), _Zone()
  token = _parse_es5(scanner, day, time, tz)
  if token is _INVALID:
    return None
  has_read_number = bool(day.comp)
  while token.kind != "end":
    if token.is_number():
      has_read_number = True
      n = int(token.value)  # type: ignore[call-overload]
      if scanner.skip_symbol(":"):
        if scanner.skip_symbol(":"):
          if not time.is_empty():
            return None
          time.add(n)
          time.add(0)
        else:
          if not time.add(n):
            return None
          if scanner.peek().is_symbol("."):
            scanner.next()
      elif scanner.skip_symbol(".") and time.is_expecting(n):
        time.add(n)
        if not scanner.peek().is_number():
          return None
        time.add_final(_read_ms(scanner.next()))
      elif tz.is_expecting(n):
        tz.minute = n
      elif time.is_expecting(n):
        time.add_final(n)
        # End, white space, "Z", "+" or "-" must follow a finished time.
        peek = scanner.peek()
        if peek.kind not in ("end", "ws") and not peek.is_keyword_z() and not peek.is_sign():
          return None
      else:
        if not day.add(n):
          return None
        scanner.skip_symbol("-")
    elif token.kind == "word":
      kind, value = token.value  # type: ignore[misc]
      if kind == _AM_PM and not time.is_empty():
        time.hour_offset = value
      elif kind == _MONTH:
        day.named_month = value
        scanner.skip_symbol("-")
      elif kind == _TZ and has_read_number:
        tz.set(value)
      else:
        # Garbage words are illegal once a number has been read, and must be separated from the first number.
        if has_read_number or scanner.peek().is_number():
          return None
    elif token.is_sign() and (tz.is_utc() or not time.is_empty()):
      tz.sign = 1 if token.value == "+" else -1
      n, length = 0, 0
      if scanner.peek().is_number():
        number = scanner.next()
        n, length = int(number.value), number.length  # type: ignore[call-overload]
      has_read_number = True
      if scanner.peek().is_symbol(":"):
        tz.hour, tz.minute = n, None
      elif length in (1, 2):
        tz.hour, tz.minute = n, 0
      elif length in (3, 4):
        tz.hour, tz.minute = n // 100, n % 100
      else:
        return None
    elif (token.is_sign() or token.is_symbol(")")) and has_read_number:
      return None
    token = scanner.next()

  ymd = day.write()
  hms = time.write()
  offset = tz.write()
  if ymd is None or hms is None or offset is None:
    return None
  return ymd, hms, offset


def _days_from_civil(year: int, month: int, day: int) -> int:
  """MakeDay for a valid month: days since 1970-01-01 (proleptic Gregorian); the day may overflow the month."""
  y = year - (month <= 2)
  era = y // 400
  yoe = y - era * 400
  doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5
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
  return yoe + era * 400 + (month <= 2), month, day


def _is_leap(year: int) -> bool:
  return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


# The instants Python's datetime can turn into a local time (years 2..9998, leaving a day of margin either side).
_MIN_PY_MS = (_days_from_civil(2, 1, 1)) * _MS_PER_DAY
_MAX_PY_MS = (_days_from_civil(9999, 1, 1)) * _MS_PER_DAY


def _equivalent_time(ms: int) -> int:
  """DateCache::EquivalentTime: the same month, day and time in a year of 2008..2035 with the same leap-ness and
  weekday of January 1. Used for years past 9999, where the zone's final rule applies as in that year."""
  days = ms // _MS_PER_DAY
  within = ms - days * _MS_PER_DAY
  year, month, day = _civil_from_days(days)
  week_day = (_days_from_civil(year, 1, 1) + 4) % 7
  recent_year = (1956 if _is_leap(year) else 1967) + (week_day * 12) % 28
  equivalent = 2008 + (recent_year + 3 * 28 - 2008) % 28
  return (_days_from_civil(equivalent, month, 1) + day - 1) * _MS_PER_DAY + within


def _offset_ms(utc_ms: int) -> int:
  """The server's UTC offset at an instant (the zone's history, as ICU reads it). Before year 2 the earliest
  offset (local mean time) holds; after 9998 the offset of the equivalent recent year."""
  if utc_ms < _MIN_PY_MS:
    utc_ms = _MIN_PY_MS
  elif utc_ms > _MAX_PY_MS:
    utc_ms = _equivalent_time(utc_ms)
  offset = datetime.fromtimestamp(utc_ms / 1000, UTC).astimezone().utcoffset()
  return int(offset.total_seconds() * 1000) if offset else 0


def _local_to_utc_ms(local_ms: int) -> int:
  """DateCache::ToUTC (ICU getOffsetFromLocal with UCAL_TZ_LOCAL_FORMER): a wall-clock time in a DST gap or overlap
  takes the offset in force before the transition."""
  probe = local_ms
  former = _offset_ms(probe - _MS_PER_DAY)
  later = _offset_ms(probe + _MS_PER_DAY)
  if former != later and _offset_ms(probe - former) != former and _offset_ms(probe - later) == later:
    return local_ms - later
  return local_ms - former


def js_date_ms(text: str) -> float | None:
  """`new Date(text).getTime()`, or None for an Invalid Date (NaN)."""
  parsed = _parse(text)
  if parsed is None:
    return None
  (year, month, day), (hour, minute, second, ms), offset = parsed
  date_ms = float(_days_from_civil(year, month, day)) * _MS_PER_DAY + ((hour * 60 + minute) * 60 + second) * 1000 + ms
  if math.isnan(offset):
    if not -_MAX_TIME_BEFORE_UTC_MS <= date_ms <= _MAX_TIME_BEFORE_UTC_MS:
      return None
    date_ms = float(_local_to_utc_ms(int(date_ms)))
  else:
    date_ms -= offset * 1000
    if not -_MAX_TIME_MS <= date_ms <= _MAX_TIME_MS:
      return None
  # TimeClip
  if abs(date_ms) > _MAX_TIME_MS:
    return None
  return float(math.trunc(date_ms))


def js_end_of_local_day_ms(now_ms: int) -> int:
  """`d = new Date(now_ms); d.setHours(23, 59, 59, 999); d.getTime()`: the end of the server's local day.

  setHours reads the local day at `now_ms` with the offset in force then, builds 23:59:59.999 as local wall time and
  converts it back with the offset in force at that wall time (DateCache::ToUTC), so on a DST changeover day the
  cutoff takes the offset after the change, not the one in force now."""
  local_now = now_ms + _offset_ms(now_ms)
  day = local_now // _MS_PER_DAY
  return _local_to_utc_ms(day * _MS_PER_DAY + _MS_PER_DAY - 1)
