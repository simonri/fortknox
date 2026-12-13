"""Riksbanken exchange rates (port of src/lib/currency/riksbanken.ts at f55bc8614).

Rates come from Riksbanken's public SWEA API (api.riksbank.se/swea/v1). One request serves a whole calendar year of
one currency and is reused in this process (the window memo), so a batch over different dates costs one request per
currency and year. A refusal (429, 5xx, network) starts a process-wide cool-off: the rest of a batch fails fast with
a retryable None, and is_exchange_rate_temporarily_unavailable tells that apart from a rate that does not exist.

The exchange_rates cache is read with the caller's session. Accounted wrote it with its own service-role client,
whatever client the caller held, because RLS refused a user session's insert. Fortknox has no client roles (PLAN 4.1
step 4): the default writer writes through the session the caller passed, in a savepoint, and the writer can be
replaced (set_exchange_rate_cache_writer_for_tests) as the TS's could. Only a SETTLED date is written.

Dates are calendar days ('YYYY-MM-DD'), what the TS's `date.toISOString().split('T')[0]` produced.
"""

import asyncio
import json
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_classifier import js_parse_int
from api.common import fetch as fetch_module
from api.common.dates import today_iso_stockholm
from api.common.format import _civil_from_days, _days_from_civil
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.shared_types import ExchangeRate
from api.currency.riksbanken_currencies import RIKSBANKEN_CURRENCIES
from api.money import Number, from_double, to_double

log = structlog.get_logger("riksbanken")

_RIKSBANKEN_CURRENCY_SET: frozenset[str] = frozenset(RIKSBANKEN_CURRENCIES)

OBSERVATIONS_URL = "https://api.riksbank.se/swea/v1/Observations"

# Never a shared HTTP cache: one URL answers for a whole year, and a stale copy would resolve yesterday from a
# response fetched before yesterday's rate existed. Reuse lives in the window memo and in exchange_rates instead.
RIKSBANKEN_REQUEST: dict[str, Any] = {"headers": {"Accept": "application/json"}, "cache": "no-store"}

LOOKBACK_DAYS = 7
"""A date without an observation (weekend, holiday) takes the latest one at most this many days back."""
WINDOW_TTL_MS = 10 * 60 * 1000
"""How long a fetched year of observations is reused in this process."""
MAX_MEMO_WINDOWS = 64
RETRY_WAIT_CAP_MS = 5000
"""Longest we wait before the one retry (DECISIONS 2026-09-02: never park a call for the limiter's full ask)."""
DEFAULT_RETRY_WAIT_MS = 800
DEFAULT_COOL_OFF_MS = 10_000
MAX_COOL_OFF_MS = 60_000
FAILURE_COOL_OFF_MS = 5000


def now_ms() -> float:
  """Date.now(); the tests replace it with a fake clock."""
  return time.time() * 1000


def _riksbanken_series_id(currency: str) -> str | None:
  return f"SEK{currency}PMI" if currency in _RIKSBANKEN_CURRENCY_SET else None


@dataclass(frozen=True, slots=True)
class _Observation:
  date: str
  rate: Decimal


@dataclass(frozen=True, slots=True)
class _RateWindow:
  observations: list[_Observation]
  fetched_at: float


class _RiksbankenUnavailableError(Exception):
  """Riksbanken refused or failed the request: a temporary state, never "no rate"."""


class ExchangeRateCacheRow(TypedDict):
  currency: str
  rate_date: str
  rate: Decimal
  observation_date: str
  source: str
  fetched_at: str


CacheWriter = Callable[[AsyncSession, ExchangeRateCacheRow], Awaitable[None]]

# Process-local state. A batch (bulk approval, bank file, sync run) is one process, so this is what turns N rows into
# one request per currency and year.
_window_memo: OrderedDict[str, _RateWindow] = OrderedDict()
_windows_in_flight: dict[str, asyncio.Task[_RateWindow]] = {}
_cool_off_until: float = 0
_UNSET: Any = object()
_cache_writer_override: Any = _UNSET


def iso_day(year: int, month: int, day: int) -> str:
  """A civil date as toISOString's date part ('YYYY-MM-DD', a 6-digit signed year outside 0..9999)."""
  if 0 <= year <= 9999:
    return f"{year:04d}-{month:02d}-{day:02d}"
  return f"{'-' if year < 0 else '+'}{abs(year):06d}-{month:02d}-{day:02d}"


def shift_days(day: str, delta: int) -> str:
  """shiftDay: a UTC 'YYYY-MM-DD' day moved by whole days."""
  year, month, dom = (int(part) for part in day[:10].split("-"))
  return iso_day(*_civil_from_days(_days_from_civil(year, month - 1, dom) + delta))


_PARSE_FLOAT = re.compile(r"[\t\n\v\f\r    -     　﻿]*([+-]?(?:Infinity|\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?))")


def parse_float(value: Any) -> Decimal:
  """parseFloat(String(value)) as the double it gives (NaN when no number leads)."""
  match = _PARSE_FLOAT.match(str(value))
  if not match:
    return Decimal("NaN")
  return from_double(float(match.group(1).replace("Infinity", "inf")))


def _is_transient_status(status: int) -> bool:
  return status == 429 or status >= 500


def _retry_after_ms(response: Any) -> float | None:
  seconds = js_parse_int(response.headers.get("retry-after") or "")
  return seconds * 1000 if seconds is not None and seconds >= 0 else None


def _start_cool_off(ms: float) -> None:
  global _cool_off_until
  _cool_off_until = max(_cool_off_until, now_ms() + ms)


async def _riksbanken_fetch(url: str) -> Any:
  try:
    return await fetch_module.fetch(url, RIKSBANKEN_REQUEST)  # type: ignore[arg-type]
  except Exception as error:
    _start_cool_off(FAILURE_COOL_OFF_MS)
    raise _RiksbankenUnavailableError(str(error)) from error


async def _request_observations(url: str) -> Any:
  """One request, at most one retry. Riksbanken limits calls per IP and says in Retry-After how long to wait: a short
  wait is honored, a long one is not waited out and not retried (the retry is certain to be refused too). Instead the
  wait becomes a cool-off for this process, so the rest of a batch fails fast with a retryable answer instead of each
  row spending five seconds on a request that cannot succeed."""
  response = await _riksbanken_fetch(url)
  if not _is_transient_status(response.status_code):
    return response

  asked = _retry_after_ms(response)
  if asked is None or asked <= RETRY_WAIT_CAP_MS:
    await response.aclose()
    await asyncio.sleep((asked if asked is not None else DEFAULT_RETRY_WAIT_MS) / 1000)
    response = await _riksbanken_fetch(url)
    if not _is_transient_status(response.status_code):
      return response

  if response.status_code == 429:
    retry_after = _retry_after_ms(response)
    _start_cool_off(min(max(retry_after if retry_after is not None else DEFAULT_COOL_OFF_MS, 1000), MAX_COOL_OFF_MS))
  else:
    _start_cool_off(FAILURE_COOL_OFF_MS)
  raise _RiksbankenUnavailableError(f"Failed to fetch exchange rate: {response.status_code}")


async def _fetch_window(series_id: str, year: int) -> _RateWindow:
  """Every observation of one currency for one calendar year, in ONE request. The range reaches LOOKBACK_DAYS before
  1 January (so the first days of the year can look back) and after 31 December (so the last days get a later
  observation and count as settled, see fetch_exchange_rate)."""
  from_day = iso_day(*_civil_from_days(_days_from_civil(year, 0, 1) - LOOKBACK_DAYS))
  to_day = iso_day(*_civil_from_days(_days_from_civil(year, 11, 31) + LOOKBACK_DAYS))
  response = await _request_observations(f"{OBSERVATIONS_URL}/{series_id}/{from_day}/{to_day}")

  # 204: nothing published in the range (a year that has not started, or a closed series). An answer, not a failure.
  if response.status_code == 204:
    return _RateWindow(observations=[], fetched_at=now_ms())
  if not response.is_success:
    raise _RiksbankenUnavailableError(f"Failed to fetch exchange rate: {response.status_code}")

  data = json.loads(await response.aread())
  observations: list[_Observation] = []
  if isinstance(data, list):
    for item in data:
      fields = item if isinstance(item, dict) else {}
      raw_date = fields.get("date")
      day = raw_date[:10] if isinstance(raw_date, str) else ""
      rate = parse_float(fields.get("value"))
      if re.match(ISO_DATE_RE, day) and rate.is_finite() and rate > 0:
        observations.append(_Observation(date=day, rate=rate))
  observations.sort(key=lambda observation: observation.date)
  return _RateWindow(observations=observations, fetched_at=now_ms())


async def _load_window(currency: str, series_id: str, year: int) -> _RateWindow:
  key = f"{currency}:{year}"
  memo = _window_memo.get(key)
  if memo is not None and now_ms() - memo.fetched_at < WINDOW_TTL_MS:
    return memo

  # Concurrent lookups (ingest resolves four pairs at a time) share one request.
  pending = _windows_in_flight.get(key)
  if pending is not None and pending.get_loop() is asyncio.get_running_loop():
    return await asyncio.shield(pending)

  if now_ms() < _cool_off_until:
    raise _RiksbankenUnavailableError("Riksbanken asked us to wait before the next request")

  async def run() -> _RateWindow:
    try:
      fetched = await _fetch_window(series_id, year)
      _window_memo.pop(key, None)
      _window_memo[key] = fetched
      if len(_window_memo) > MAX_MEMO_WINDOWS:
        _window_memo.popitem(last=False)
      return fetched
    finally:
      if _windows_in_flight.get(key) is task:
        del _windows_in_flight[key]

  task = asyncio.ensure_future(run())
  _windows_in_flight[key] = task
  return await asyncio.shield(task)


def _resolve_observation(observations: list[_Observation], day: str) -> _Observation | None:
  """The observation for `day`, or the latest earlier one within the look-back."""
  earliest = shift_days(day, -LOOKBACK_DAYS)
  for observation in reversed(observations):
    if observation.date > day:
      continue
    return observation if observation.date >= earliest else None
  return None


def is_exchange_rate_temporarily_unavailable(currency: str) -> bool:
  """True while Riksbanken has just rate-limited or failed a request and the wait it asked for has not passed. A
  lookup that came back None in that state hit a temporary refusal, not a missing rate: a caller holding a staged
  operation hands it back for a later approval instead of consuming it."""
  return _riksbanken_series_id(currency) is not None and now_ms() < _cool_off_until


def _db_day(day: str) -> date:
  """A 'YYYY-MM-DD' day as the date column takes it (a day Python cannot hold fails the cache step, best-effort)."""
  return date.fromisoformat(day[:10])


def _day_text(value: Any) -> str:
  return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def _session_cache_writer(session: AsyncSession, row: ExchangeRateCacheRow) -> None:
  """The default writer: an upsert through the caller's session, in a savepoint (module docstring)."""
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source, fetched_at)
        VALUES (:currency, :rate_date, :rate, :observation_date, :source, :fetched_at)
        ON CONFLICT (currency, rate_date) DO UPDATE SET
          rate = EXCLUDED.rate,
          observation_date = EXCLUDED.observation_date,
          source = EXCLUDED.source,
          fetched_at = EXCLUDED.fetched_at
      """),
      {
        "currency": row["currency"],
        "rate_date": _db_day(row["rate_date"]),
        "rate": row["rate"],
        "observation_date": _db_day(row["observation_date"]),
        "source": row["source"],
        "fetched_at": datetime.fromisoformat(row["fetched_at"]),
      },
    )


def _rate_cache_writer() -> CacheWriter | None:
  """The one writer of exchange_rates (rateCacheWriter)."""
  if _cache_writer_override is not _UNSET:
    return _cache_writer_override
  return _session_cache_writer


def reset_exchange_rate_state_for_tests() -> None:
  """Clears the window memo, the cool-off and any injected cache writer."""
  global _cool_off_until, _cache_writer_override
  _window_memo.clear()
  _windows_in_flight.clear()
  _cool_off_until = 0
  _cache_writer_override = _UNSET


def set_exchange_rate_cache_writer_for_tests(writer: CacheWriter | None) -> None:
  """Stands in for the writer of exchange_rates (None: no writer configured)."""
  global _cache_writer_override
  _cache_writer_override = writer


def _is_settled_cache_row(rate_date: str, observation_date: str, fetched_at: Any) -> bool:
  """Whether a cached row is final for its date. The date's own observation always is. An earlier day's observation
  (a look-back) is final only when the row was fetched after the date was over: by then Riksbanken had published
  every observation up to it, so the look-back means the date has none of its own (a weekend, a holiday). A look-back
  fetched on the date or before it may be a date Riksbanken had not published yet, answered with the day before
  (crm#1740); the writer stores only settled dates, so every row it writes passes this check."""
  if observation_date == rate_date:
    return True
  if observation_date > rate_date:
    return False
  fetched: datetime | None = None
  if isinstance(fetched_at, datetime):
    fetched = fetched_at
  elif isinstance(fetched_at, str):
    try:
      fetched = datetime.fromisoformat(fetched_at)
    except ValueError:
      fetched = None
  if fetched is None:
    return False
  if fetched.tzinfo is None:
    fetched = fetched.replace(tzinfo=UTC)
  return fetched >= datetime.fromisoformat(f"{shift_days(rate_date, 1)}T00:00:00+00:00")


async def read_cached_rate(session: AsyncSession, currency: str, rate_date: str) -> ExchangeRate | None:
  """The cached rate for a date, or None on a miss. A row that may predate the date's own observation
  (_is_settled_cache_row) is a miss too: the caller looks the date up again, and fetch_exchange_rate replaces the row
  once settled. Cache reads are best-effort: a cache failure never blocks a rate."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT rate, observation_date, fetched_at FROM exchange_rates WHERE currency = :c AND rate_date = :d"),
          {"c": currency, "d": _db_day(rate_date)},
        )
      ).one_or_none()
  except Exception:
    return None
  if row is None:
    return None
  observation_date = _day_text(row.observation_date)
  if not _is_settled_cache_row(rate_date, observation_date, row.fetched_at):
    return None
  return {"currency": currency, "rate": from_double(float(row.rate)), "date": observation_date}  # type: ignore[typeddict-item]


async def _write_cached_rate(session: AsyncSession, currency: str, rate_date: str, observation: _Observation) -> None:
  """Best-effort cache write of one settled (currency, rate_date) answer. The value is Riksbanken's own observation:
  nothing a caller supplies reaches the row except the currency (checked against RIKSBANKEN_CURRENCIES) and the date
  asked for. It replaces a row already there: a write follows only a cache miss, so such a row is one
  read_cached_rate does not trust, and a settled answer is final."""
  writer = _rate_cache_writer()
  if writer is None:
    return
  try:
    await writer(
      session,
      {
        "currency": currency,
        "rate_date": rate_date,
        "rate": observation.rate,
        "observation_date": observation.date,
        "source": "riksbanken",
        "fetched_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
      },
    )
  except Exception as error:
    # best-effort: a cache write failure must never block the rate
    log.warning("exchange rate cache not written", currency=currency, rateDate=rate_date, reason=str(error))


async def _read_latest_cached_rate(session: AsyncSession, currency: str, on_or_before: str) -> ExchangeRate | None:
  """The most recent cached answer on or before the date, for when Riksbanken cannot be reached. Bounded by the same
  look-back as a live answer: an observation older than that is not this date's rate, and a retryable refusal is
  better than booking at a rate from another month."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("""
            SELECT rate, observation_date FROM exchange_rates
            WHERE currency = :c AND rate_date <= :d AND observation_date >= :earliest
            ORDER BY rate_date DESC LIMIT 1
          """),
          {"c": currency, "d": _db_day(on_or_before), "earliest": _db_day(shift_days(on_or_before, -LOOKBACK_DAYS))},
        )
      ).one_or_none()
  except Exception:
    return None
  if row is None:
    return None
  return {"currency": currency, "rate": from_double(float(row.rate)), "date": _day_text(row.observation_date)}  # type: ignore[typeddict-item]


def exchange_rate_date(day: str | date | None = None) -> str:
  """The day a rate is read for, the rate cache's key: the date asked for (an instant's UTC day, as toISOString),
  else the Swedish today."""
  if isinstance(day, datetime):
    instant = day if day.tzinfo is not None else day.replace(tzinfo=UTC)
    return instant.astimezone(UTC).date().isoformat()
  if isinstance(day, date):
    return day.isoformat()
  return day or today_iso_stockholm()


async def fetch_exchange_rate(currency: str, day: str | date | None = None, session: AsyncSession | None = None) -> ExchangeRate | None:
  """The exchange rate for a currency on a day (the Swedish today when None), from Riksbanken's public API. A date
  without an observation (weekend, holiday, not published yet) takes the latest earlier one, at most LOOKBACK_DAYS
  back.

  Pass `session` to use the shared exchange_rates cache. Only a SETTLED date is written: one Riksbanken has published
  an observation on or after. Today before publication, or a date ahead, resolves to the latest observation but is not
  stored. Without `session` nothing is read from or written to the table (a dry run relies on that).

  When Riksbanken is unreachable or rate-limited, the most recent CACHED observation within the look-back; with none,
  None: never a hardcoded number, and never 1. is_exchange_rate_temporarily_unavailable tells a temporary refusal from
  a rate that does not exist. A currency outside RIKSBANKEN_CURRENCIES is the permanent kind: None without a request,
  logged at info, never as an error."""
  if currency == "SEK":
    return {"currency": "SEK", "rate": Decimal(1), "date": today_iso_stockholm()}

  formatted_date = exchange_rate_date(day)

  series_id = _riksbanken_series_id(currency)
  if not series_id:
    # An answer, not a failure: real documents carry currencies Riksbanken publishes no series for, and every caller
    # turns this None into its own honest outcome. Logged at error, it paged once per inbox item checked.
    log.info("no Riksbanken series for currency: no rate", currency=currency)
    return None

  if session is not None:
    cached = await read_cached_rate(session, currency, formatted_date)
    if cached:
      return cached

  try:
    year = await _load_window(currency, series_id, int(formatted_date[:4]))
    observation = _resolve_observation(year.observations, formatted_date)
    if observation is None:
      return None

    latest = year.observations[-1]
    if session is not None and formatted_date <= latest.date:
      await _write_cached_rate(session, currency, formatted_date, observation)
    return {"currency": currency, "rate": observation.rate, "date": observation.date}  # type: ignore[typeddict-item]
  except Exception as error:
    # warn, not error: with the cached fallback below this is a degraded-mode path, and the caller's row stays
    # retryable either way.
    log.warning("Error fetching exchange rate:", error=str(error))
    if session is not None:
      cached = await _read_latest_cached_rate(session, currency, formatted_date)
      if cached:
        return cached
    return None


def convert_to_sek(amount: Number, exchange_rate: Number) -> Decimal:
  """amount * exchangeRate: the double product the TS computed, returned as its Decimal. convertToSEK is gone at
  f55bc8614 (its callers moved to currency_utils.sek_of_foreign); kept while Fortknox callers still at the old pin
  use it (FOLLOWUPS)."""
  return from_double(to_double(amount) * to_double(exchange_rate))


__all__ = [
  "RIKSBANKEN_CURRENCIES",
  "convert_to_sek",
  "exchange_rate_date",
  "fetch_exchange_rate",
  "is_exchange_rate_temporarily_unavailable",
  "read_cached_rate",
  "reset_exchange_rate_state_for_tests",
  "set_exchange_rate_cache_writer_for_tests",
]
