"""Riksbanken exchange rates (port of src/lib/currency/riksbanken.ts, ported early by ledger.api.01).

Rates come from Riksbanken's public SWEA API (api.riksbank.se/swea/v1), through the shared exchange_rates cache when a
session is passed. exchange_rates is tenant-free reference data; Accounted wrote it with the service-role client only
(a user client must not poison a (currency, rate_date) pair for every tenant). Fortknox has no client roles (PLAN 4.1
step 4): the API is the only writer, so every server path writes it.

Dates are UTC calendar days ('YYYY-MM-DD'), what the TS's `date.toISOString().split('T')[0]` produced.
"""

import asyncio
import json
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_classifier import js_parse_int
from api.common import fetch as fetch_module
from api.common.dates import today_iso_stockholm
from api.common.format import _civil_from_days, _days_from_civil, intl_decimal
from api.common.shared_types import Currency, ExchangeRate
from api.money import Number, from_double, to_double

log = structlog.get_logger("riksbanken")

# Riksbanken series ids per currency.
SERIES_IDS: dict[str, str] = {
  "SEK": "",
  "EUR": "SEKEURPMI",
  "USD": "SEKUSDPMI",
  "GBP": "SEKGBPPMI",
  "NOK": "SEKNOKPMI",
  "DKK": "SEKDKKPMI",
  "CHF": "SEKCHFPMI",
}

_HEADERS = {"Accept": "application/json"}
BASE_URL = "https://api.riksbank.se/swea/v1/Observations"


def utc_today() -> str:
  """`new Date().toISOString().split('T')[0]`."""
  return datetime.now(UTC).date().isoformat()


def exchange_rate_date(day: str | None = None) -> str:
  """The day a rate is read for, the rate cache's key: the date asked for, else the Swedish today (riksbanken.ts
  exchangeRateDate, ported early by ledger.delta.01)."""
  return day or today_iso_stockholm()


def iso_day(year: int, month: int, day: int) -> str:
  """A civil date as toISOString's date part ('YYYY-MM-DD', a 6-digit signed year outside 0..9999)."""
  if 0 <= year <= 9999:
    return f"{year:04d}-{month:02d}-{day:02d}"
  return f"{'-' if year < 0 else '+'}{abs(year):06d}-{month:02d}-{day:02d}"


def shift_days(day: str, delta: int) -> str:
  """`d.setDate(d.getDate() + delta)` on a UTC 'YYYY-MM-DD' day."""
  year, month, dom = (int(part) for part in day.split("-"))
  return iso_day(*_civil_from_days(_days_from_civil(year, month - 1, dom) + delta))


_PARSE_FLOAT = re.compile(r"[\t\n\v\f\r    -     　﻿]*([+-]?(?:Infinity|\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?))")


def parse_float(value: Any) -> Decimal:
  """parseFloat(String(value)) as the double it gives (NaN when no number leads)."""
  match = _PARSE_FLOAT.match(str(value))
  if not match:
    return Decimal("NaN")
  return from_double(float(match.group(1).replace("Infinity", "inf")))


async def _fetch_with_retry(url: str) -> Any:
  """One retry on 429/5xx, honoring Retry-After (capped at 5 s). Riksbanken rate-limits the public API; without this
  the morning sync's fan-out turned a single 429 into a failed rate for the whole batch."""
  first = await fetch_module.fetch(url, {"headers": _HEADERS})
  if first.status_code != 429 and first.status_code < 500:
    return first
  retry_after = js_parse_int(first.headers.get("retry-after") or "")
  delay_ms = min(retry_after * 1000, 5000) if retry_after is not None else 800
  await first.aclose()
  await asyncio.sleep(delay_ms / 1000)
  return await fetch_module.fetch(url, {"headers": _HEADERS})


async def _json(response: Any) -> Any:
  return json.loads(await response.aread())


async def read_cached_rate(session: AsyncSession, currency: Currency, rate_date: str) -> ExchangeRate | None:
  """The cached rate for (currency, rate_date), or None. Cache reads are best-effort: a cache failure never blocks
  a rate."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("SELECT rate, observation_date FROM exchange_rates WHERE currency = :c AND rate_date = :d"),
          {"c": currency, "d": _db_day(rate_date)},
        )
      ).one_or_none()
  except Exception:
    return None
  if row is None:
    return None
  return {"currency": currency, "rate": from_double(float(row.rate)), "date": _day_text(row.observation_date)}


def _db_day(day: str) -> date:
  """A 'YYYY-MM-DD' day as the date column takes it (a day Python cannot hold fails the cache step, best-effort)."""
  return date.fromisoformat(day[:10])


def _day_text(value: Any) -> str:
  return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def _write_cached_rate(session: AsyncSession, currency: Currency, rate_date: str, rate: ExchangeRate) -> None:
  """Best-effort cache write (the first writer of a (currency, rate_date) wins)."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source)
          VALUES (:c, :d, :rate, :obs, 'riksbanken')
          ON CONFLICT (currency, rate_date) DO NOTHING
        """),
        {"c": currency, "d": _db_day(rate_date), "rate": rate["rate"], "obs": _db_day(rate["date"])},
      )
  except Exception:
    return


async def _read_latest_cached_rate(session: AsyncSession, currency: Currency, on_or_before: str) -> ExchangeRate | None:
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("""
            SELECT rate, observation_date FROM exchange_rates
            WHERE currency = :c AND rate_date <= :d ORDER BY rate_date DESC LIMIT 1
          """),
          {"c": currency, "d": _db_day(on_or_before)},
        )
      ).one_or_none()
  except Exception:
    return None
  if row is None:
    return None
  return {"currency": currency, "rate": from_double(float(row.rate)), "date": _day_text(row.observation_date)}


class _RateUnavailable(Exception):
  pass


async def fetch_exchange_rate(currency: Currency, day: str | None = None, session: AsyncSession | None = None) -> ExchangeRate | None:
  """The rate for a currency on a day (the Swedish today when None), read through the exchange_rates cache when a session is
  given. When Riksbanken is unreachable or rate-limited even after one retry, the most recent CACHED observation on
  or before the day; with no cache hit either, None, never a hardcoded number (made-up fallback rates used to get
  booked silently into amount_sek)."""
  if currency == "SEK":
    return {"currency": "SEK", "rate": Decimal(1), "date": today_iso_stockholm()}

  formatted_date = exchange_rate_date(day)
  series_id = SERIES_IDS.get(currency)
  if not series_id:
    log.error(f"Unknown currency: {currency}")
    return None

  if session is not None:
    cached = await read_cached_rate(session, currency, formatted_date)
    if cached:
      return cached

  try:
    response = await _fetch_with_retry(f"{BASE_URL}/{series_id}/{formatted_date}/{formatted_date}")
    result: ExchangeRate | None = None

    if response.status_code == 429 or response.status_code >= 500:
      # Rate-limited or unavailable even after the retry: the 7-day range request would hit the same limiter.
      raise _RateUnavailable(f"Failed to fetch exchange rate: {response.status_code}")

    if response.is_success and response.status_code != 204:
      data = await _json(response)
      if data and len(data) > 0:
        result = {"currency": currency, "rate": parse_float(data[0]["value"]), "date": data[0]["date"]}

    # 204 / empty / 404: no observation for this exact day (weekend, holiday, not published yet): the latest of the
    # 7 days before.
    if not result:
      start = shift_days(formatted_date, -7)
      fallback = await _fetch_with_retry(f"{BASE_URL}/{series_id}/{start}/{formatted_date}")
      if not fallback.is_success or fallback.status_code == 204:
        raise _RateUnavailable(f"Failed to fetch exchange rate: {fallback.status_code}")
      fallback_data = await _json(fallback)
      if fallback_data and len(fallback_data) > 0:
        latest = fallback_data[-1]
        result = {"currency": currency, "rate": parse_float(latest["value"]), "date": latest["date"]}

    if result and session is not None:
      await _write_cached_rate(session, currency, formatted_date, result)
    return result
  except Exception as error:
    # A degraded-mode path: the cached fallback below, and the transaction stays repairable either way.
    log.warning("Error fetching exchange rate:", error=str(error))
    if session is not None:
      cached = await _read_latest_cached_rate(session, currency, formatted_date)
      if cached:
        return cached
    return None


# Display-only fallback rates: fetch_multiple_rates keeps its fully-populated contract with them. The booking path
# (fetch_exchange_rate) never returns them.
_FALLBACK_RATES: dict[str, str] = {"SEK": "1", "EUR": "11.5", "USD": "10.5", "GBP": "13.5", "NOK": "1.0", "DKK": "1.55", "CHF": "11.9"}


def _fallback_rate(currency: Currency) -> ExchangeRate:
  return {"currency": currency, "rate": Decimal(_FALLBACK_RATES[currency]), "date": utc_today()}


def convert_to_sek(amount: Number, exchange_rate: Number) -> Decimal:
  """amount * exchangeRate: the double product the TS computed, returned as its Decimal."""
  return from_double(to_double(amount) * to_double(exchange_rate))


_SYMBOLS = {"SEK": "kr", "EUR": "€", "USD": "$", "GBP": "£", "NOK": "kr", "DKK": "kr", "CHF": "CHF"}


def format_currency_amount(amount: Any, currency: Currency) -> str:
  """sv-SE with two decimals: '€1 234,50' for EUR/USD/GBP, else '1 234,50 SEK'."""
  formatted = intl_decimal(amount, minimum_fraction_digits=2, maximum_fraction_digits=2)
  if currency in ("EUR", "USD", "GBP"):
    return f"{_SYMBOLS[currency]}{formatted}"
  return f"{formatted} {currency}"


async def fetch_multiple_rates(currencies: Sequence[Currency], day: str | None = None) -> dict[Currency, ExchangeRate]:
  """Every requested currency's rate (SEK always included at 1); a failure takes the display fallback rate."""
  results: dict[Currency, ExchangeRate] = {"SEK": {"currency": "SEK", "rate": Decimal(1), "date": day or utc_today()}}
  non_sek = [c for c in currencies if c != "SEK"]
  if not non_sek:
    return results
  settled = await asyncio.gather(*(fetch_exchange_rate(c, day) for c in non_sek), return_exceptions=True)
  for currency, outcome in zip(non_sek, settled, strict=True):
    results[currency] = outcome if outcome and not isinstance(outcome, BaseException) else _fallback_rate(currency)
  return results


async def fetch_rate_range(currency: Currency, from_day: str, to_day: str) -> list[ExchangeRate]:
  """The observations over a day range, sorted by date."""
  if currency == "SEK":
    return [{"currency": "SEK", "rate": Decimal(1), "date": from_day}]
  series_id = SERIES_IDS.get(currency)
  if not series_id:
    log.error(f"Unknown currency: {currency}")
    return []
  try:
    response = await fetch_module.fetch(f"{BASE_URL}/{series_id}/{from_day}/{to_day}", {"headers": _HEADERS})
    if not response.is_success:
      log.error(f"Failed to fetch rate range: {response.status_code}")
      return []
    data = await _json(response)
    if not isinstance(data, list):
      return []
    rates: list[ExchangeRate] = [{"currency": currency, "rate": parse_float(item["value"]), "date": item["date"]} for item in data]
    return sorted(rates, key=lambda r: r["date"])
  except Exception as error:
    log.error("Error fetching rate range:", error=str(error))  # noqa: TRY400 (the TS's log.error)
    return []


async def fetch_latest_rate(currency: Currency) -> ExchangeRate | None:
  """The latest published rate (today's may not be out yet)."""
  if currency == "SEK":
    return {"currency": "SEK", "rate": Decimal(1), "date": utc_today()}
  series_id = SERIES_IDS.get(currency)
  if not series_id:
    log.error(f"Unknown currency: {currency}")
    return None
  try:
    response = await fetch_module.fetch(f"{BASE_URL}/{series_id}", {"headers": _HEADERS})
    if not response.is_success:
      log.error(f"Failed to fetch latest rate: {response.status_code}")
      return None
    data = await _json(response)
    if not isinstance(data, list) or len(data) == 0:
      return None
    latest = data[-1]
    return {"currency": currency, "rate": parse_float(latest["value"]), "date": latest["date"]}
  except Exception as error:
    log.error("Error fetching latest rate:", error=str(error))  # noqa: TRY400 (the TS's log.error)
    return _fallback_rate(currency)
