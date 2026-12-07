"""Small pure company helpers (ports of src/lib/company/offers-payroll.ts, connection-iban.ts, fiscal-year.ts,
first-year-defaults.ts and compute-fiscal-period.ts; snapshot-bank.ts ported early from tenancy.api.04).

`_today()` / `_now_ms()` are the clock (the TS's `new Date()` / `Date.now()`); tests replace them.
"""

import calendar
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from api.bookkeeping import service as bookkeeping_service
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import org_number_key
from api.common.js_json import js_number, js_to_number
from api.common.zod import compile_js_regex
from api.companies.entity_type import fiscal_year_locked_to_calendar, is_entity_type, uses_personnummer_as_org_number
from api.payment_files import service as payment_files_service


def _today() -> date:
  """Today's Stockholm calendar date (the TS's `new Date()` read through stockholmYearMonth)."""
  return date.fromisoformat(today_iso_stockholm())


def _now_ms() -> float:
  return time.time() * 1000


def _js_or_one(value: Any) -> Any:
  """`value || 1`: JS falsy (None, 0, '', NaN, False) becomes 1."""
  if value is None or value is False or value == 0 or value == "" or (isinstance(value, float) and math.isnan(value)):
    return 1
  return value


# ── offers-payroll.ts ─────────────────────────────────────────────────


def offers_payroll(entity_type: Any, pays_salaries: bool | None) -> bool:
  """Whether the product offers payroll to a company: every juridisk person by default; a form whose org number is
  the owner's personnummer (enskild firma) only when company_settings.pays_salaries is true. A missing or unknown
  form never counts as a juridisk person, so the flag alone decides. #782"""
  return (is_entity_type(entity_type) and not uses_personnummer_as_org_number(entity_type)) or pays_salaries is True


# ── connection-iban.ts ────────────────────────────────────────────────

_WHITESPACE = compile_js_regex(r"\s")
_IBAN = compile_js_regex(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")


def unique_connection_iban(rows: Any) -> str | None:
  """The IBAN to suggest for the SEK invoice payment account: the compact uppercase IBAN when every remaining row (the
  caller pre-filters to accounts a live connection vouches for) agrees on a single valid one, else None. Rows come
  from an unvalidated result, so every level is checked."""
  if not isinstance(rows, list):
    return None
  seen: list[str] = []
  for row in rows:
    if not isinstance(row, dict):
      continue
    iban = row.get("iban")
    if not isinstance(iban, str):
      continue
    compact = _WHITESPACE.sub("", iban).upper()
    if not _IBAN.search(compact):
      continue
    if compact not in seen:
      seen.append(compact)
    if len(seen) > 1:
      return None
  return seen[0] if len(seen) == 1 else None


_JS_LINE_TERMINATORS = frozenset((0x0A, 0x0D, 0x2028, 0x2029))


def format_iban_groups(iban: str) -> str:
  """Display form: groups of four, "SE12 3456 ...". Storage stays compact.

  `iban.replace(/(.{4})/g, '$1 ').trim()`: JS `.` takes one UTF-16 code unit (no `u` flag) and no line terminator,
  so the groups are counted in code units (an astral character is two), not in Python code points."""
  from api.common.zod import js_trim

  raw = iban.encode("utf-16-le", "surrogatepass")
  units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
  out: list[int] = []
  i = 0
  while i < len(units):
    group = units[i : i + 4]
    if len(group) == 4 and not any(u in _JS_LINE_TERMINATORS for u in group):
      out += [*group, 0x20]
      i += 4
    else:
      out.append(units[i])
      i += 1
  joined = b"".join(u.to_bytes(2, "little") for u in out).decode("utf-16-le", "surrogatepass")
  return js_trim(joined)


# ── fiscal-year.ts ────────────────────────────────────────────────────


def fiscal_year_start_month_for(settings: Mapping[str, Any] | None) -> int:
  """The month (1-12) a company's räkenskapsår starts by its settings. A form bound to the calendar year starts in
  January whatever the setting says (BFL 3 kap.); a recorded year outranks this month (nextFiscalYearRange)."""
  entity_type = (settings or {}).get("entity_type")
  if is_entity_type(entity_type) and fiscal_year_locked_to_calendar(entity_type):
    return 1
  return int(_js_or_one((settings or {}).get("fiscal_year_start_month")))


def _stockholm_year_month(today: date | None) -> tuple[float, float]:
  """stockholmYearMonth(today): Number() of the year and month slices of the sv-SE Stockholm date (an unpadded year,
  so a year below 1000 or past 9999 reads as NaN or a cut number, as in JS). An instant (a datetime) is read as its
  Stockholm calendar day; a bare date already is one; None is now."""
  if today is None:
    today = _today()
  if isinstance(today, datetime):
    try:
      today = date.fromisoformat(today_iso_stockholm(today))
    except OverflowError:
      # Only the last Stockholm hours of 9999-12-31 UTC, whose Swedish day is 10000-01-01.
      return js_to_number("1000"), js_to_number("-0")
  shown = f"{today.year}-{today.month:02d}-{today.day:02d}"
  return js_to_number(shown[0:4]), js_to_number(shown[5:7])


def _js_year(year: float) -> str:
  """A year number as a template literal prints it (NaN as `NaN`)."""
  return "NaN" if math.isnan(year) else js_number(year)


def get_current_fiscal_year_start(settings: Mapping[str, Any] | None, today: date | None = None) -> str:
  """ISO date of the start of the fiscal year containing `today` (its Stockholm calendar day), from
  fiscal_year_start_month; a form bound to the calendar year starts in January (BFL)."""
  start_month = fiscal_year_start_month_for(settings)
  current_year, month = _stockholm_year_month(today)
  year = current_year if month >= start_month else current_year - 1
  return f"{_js_year(year)}-{start_month:02d}-01"


def get_previous_fiscal_year_start(settings: Mapping[str, Any] | None, today: date | None = None) -> str:
  """ISO date of the start of the PREVIOUS fiscal year (to backfill the year that just closed)."""
  start_month = fiscal_year_start_month_for(settings)
  year, month = _stockholm_year_month(today)
  current_year_start = year if month >= start_month else year - 1
  return f"{_js_year(current_year_start - 1)}-{start_month:02d}-01"


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DAY_MS = 24 * 60 * 60 * 1000


def _instant_ms(value: str | datetime) -> int:
  """The instant's JS `getTime()`: whole milliseconds since the epoch, kept an int so the day quotient below is the
  one correctly rounded division JS did (a float timestamp would carry error into `ceil`)."""
  if isinstance(value, str):
    # A bare ISO date pinned to UTC midnight, as `new Date(v + 'T00:00:00Z')`.
    parsed = datetime.fromisoformat(value + "T00:00:00+00:00")
  else:
    parsed = value if value.tzinfo else value.replace(tzinfo=UTC)
  return (parsed - _EPOCH) // timedelta(milliseconds=1)


def days_between(from_: str | datetime, to: str | datetime | None = None) -> int:
  """Whole days from `from_` to `to` (default now), rounded up, never negative. String operands are UTC dates."""
  to_ms = _instant_ms(to) if to is not None else math.trunc(_now_ms())
  diff = to_ms - _instant_ms(from_)
  return max(0, math.ceil(diff / _DAY_MS))


# ── first-year-defaults.ts ────────────────────────────────────────────

_START_MONTH_DAY = compile_js_regex(r"^(\d{1,2})-\d{1,2}$")
# The largest instant a JS Date holds (±8.64e15 ms).
_JS_DATE_MAX_MS = 8.64e15


def parse_start_month_day(value: str | None) -> int | None:
  """TIC v2's `startMonthDay` ("MM-DD") as a month 1-12; None on missing or malformed input."""
  if not value:
    return None
  match = _START_MONTH_DAY.search(value)
  if not match:
    return None
  month = int(match.group(1))
  return month if 1 <= month <= 12 else None


@dataclass(frozen=True, slots=True)
class FirstYearDefaults:
  is_first_fiscal_year: bool
  first_year_start: str | None


def derive_first_year_defaults(registration_date: float | None, now: float | None = None, *, no_closed_period: bool = False) -> FirstYearDefaults:
  """First-year defaults from TIC's `registrationDate` (epoch ms): a company registered less than 12 months ago, or
  less than 18 when the registry shows no closed period (BFL 3 kap 3 §), is in its first räkenskapsår, seeded to start
  on the registration day itself (UTC date, as the onboarding shows it). An aktiebolag is bokföringsskyldigt from its
  registration and only the first year may start mid-month (BFL 2 and 3 kap.), so rounding to the 1st of the month
  seeded a start before the company existed (crm#1140). Only ever a confirm-question suggestion."""
  empty = FirstYearDefaults(is_first_fiscal_year=False, first_year_start=None)
  if not registration_date or not math.isfinite(registration_date) or abs(registration_date) > _JS_DATE_MAX_MS:
    return empty
  # `new Date(ms).getTime()`: TimeClip drops the fraction toward zero.
  reg_ms = math.trunc(registration_date)
  now = _now_ms() if now is None else now
  window_months = 18 if no_closed_period else 12
  months_ago = (now - reg_ms) / (1000 * 60 * 60 * 24 * 30.44)
  if months_ago >= window_months:
    return empty
  return FirstYearDefaults(is_first_fiscal_year=True, first_year_start=_js_iso_string(reg_ms)[:10])


def _js_iso_string(ms: int) -> str:
  """The date part of `new Date(ms).toISOString()` over the whole JS Date range: years 0..9999 as four digits, others
  as a signed six-digit expanded year (`+010000`, `-000001`), so `.slice(0, 10)` cuts it where JS does."""
  year, month, day = _utc_civil(ms)
  shown = f"{year:04d}" if 0 <= year <= 9999 else f"{'+' if year > 0 else '-'}{abs(year):06d}"
  return f"{shown}-{month:02d}-{day:02d}"


def _utc_civil(ms: int) -> tuple[int, int, int]:
  """getUTCFullYear / getUTCMonth()+1 / getUTCDate over the whole JS Date range (years -271821..275760; Python's
  datetime stops at 9999): the proleptic Gregorian civil date of the day number (days_from_civil inverted, H.
  Hinnant)."""
  z = ms // _DAY_MS + 719468
  era = z // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  day = doy - (153 * mp + 2) // 5 + 1
  month = mp + 3 if mp < 10 else mp - 9
  year = yoe + era * 400 + (1 if month <= 2 else 0)
  return year, month, day


# ── compute-fiscal-period.ts ──────────────────────────────────────────


# The name a company's first räkenskapsår gets when its creator says the company is in its first year
# (is_first_fiscal_year). That answer is not stored anywhere else, so the name is how a later reader knows that no
# räkenskapsår came before this one.
_FIRST_YEAR_NAME = "Första räkenskapsåret"
_FIRST_YEAR_NAME_SHAPE = compile_js_regex(r"^Första räkenskapsåret \d{4}(?:\/\d{4})?$")


def is_declared_first_fiscal_year_name(name: str | None) -> bool:
  """Whether a fiscal period carries the name compute_fiscal_period gives a declared first räkenskapsår. A renamed
  period no longer says so, and is read like any other year."""
  from api.common.zod import js_trim

  return isinstance(name, str) and _FIRST_YEAR_NAME_SHAPE.search(js_trim(name)) is not None


@dataclass(frozen=True, slots=True)
class ComputedFiscalPeriod:
  error: str | None
  start_str: str
  end_str: str
  period_name: str


def compute_fiscal_period(s: dict[str, Any]) -> ComputedFiscalPeriod:
  """The first fiscal period for a newly created company from the onboarding settings: the first-year dates verbatim
  (BFL 3 kap.) when all three helpers are set, else the räkenskapsår running today by fiscal_year_start_month.
  Returns the dates, a Swedish period name and the validation error (None when valid)."""
  is_first_year = s.get("is_first_fiscal_year")
  first_year_start = s.get("first_year_start")
  first_year_end = s.get("first_year_end")

  if is_first_year and first_year_start and first_year_end:
    start_str, end_str = first_year_start, first_year_end
    start_year = bookkeeping_service.parse_date_parts(first_year_start)[0]
    end_year = bookkeeping_service.parse_date_parts(first_year_end)[0]
    period_name = f"{_FIRST_YEAR_NAME} {start_year}" if start_year == end_year else f"{_FIRST_YEAR_NAME} {start_year}/{end_year}"
  else:
    # The year running today: a broken year that starts in July is, in January, the one that began last July, never
    # the one still to come.
    start_str = get_current_fiscal_year_start(s)
    start_year, start_month, _ = bookkeeping_service.parse_date_parts(start_str)
    if start_month == 1:
      end_year, end_month = start_year, 12
    else:
      end_year, end_month = start_year + 1, start_month - 1
    last_day = calendar.monthrange(end_year, end_month)[1]
    end_str = f"{end_year}-{end_month:02d}-{last_day:02d}"
    period_name = f"Räkenskapsår {start_year}" if start_month == 1 else f"Räkenskapsår {start_year}/{start_year + 1}"

  entity_type = s.get("entity_type")
  validation_error = bookkeeping_service.validate_period_duration(
    start_str,
    end_str,
    is_first_period=bool(is_first_year),
    calendar_year_only=is_entity_type(entity_type) and fiscal_year_locked_to_calendar(entity_type),
  )
  if validation_error:
    return ComputedFiscalPeriod(error=validation_error, start_str="", end_str="", period_name="")
  return ComputedFiscalPeriod(error=None, start_str=start_str, end_str=end_str, period_name=period_name)


# ── snapshot-bank.ts (ported early from tenancy.api.04) ───────────────

_SEPARATORS = compile_js_regex(r"[-\s]")
_NON_ALNUM = compile_js_regex(r"[^0-9A-Za-z]")


def _party_org_key(value: str | None) -> str | None:
  """partyOrgKey (lib/invariants/org-number.ts): the 10-digit key for a Swedish number, the letters and digits in
  upper case for any other."""
  if not value:
    return None
  return org_number_key(value) or (_NON_ALNUM.sub("", value).upper() or None)


def _same_org_number(a: str | None, b: str | None) -> bool:
  """sameOrgNumber (lib/invariants/org-number.ts, platform's, not yet in api.common.invariants.org_number): whether two
  written numbers are the same number. A side with nothing on it is not the same as anything."""
  key = _party_org_key(a)
  return key is not None and key == _party_org_key(b)


def bankgiro_from_tic_snapshot(snapshot: Any, company_org_number: str | None) -> str | None:
  """The company's bankgiro from the cached TIC snapshot (companies.tic_snapshot), as a suggestion only: the raw
  digits of the first bankgiro-typed account that passes the Luhn check, and only when the snapshot's orgNumber is
  this company's. Every level of the unvalidated registry JSON is checked."""
  if not isinstance(snapshot, dict):
    return None
  snapshot_org = snapshot.get("orgNumber")
  if not isinstance(snapshot_org, str) or not _same_org_number(snapshot_org, company_org_number):
    return None
  accounts = snapshot.get("bankAccounts")
  if not isinstance(accounts, list):
    return None
  for entry in accounts:
    if not isinstance(entry, dict):
      continue
    account_number = entry.get("accountNumber")
    if entry.get("type") != "bankgiro" or not isinstance(account_number, str):
      continue
    digits = _SEPARATORS.sub("", account_number)
    if payment_files_service.validate_bankgiro_number(digits):
      return digits
  return None
