"""src/lib/currency/__tests__/riksbanken.test.ts (the fetch cases; convertToSEK and formatCurrencyAmount were ported by
ledger.api.01 in test_ledger_services.py TestConvertAndFormat) and src/lib/currency/__tests__/currencies.test.ts.

global.fetch spies become a fake api.common.fetch.fetch that answers from a queue (or per series where requests run
concurrently) and records the URLs. The exchange_rates cache cases run against the migrated database: a cached row is
a row the test inserts, and the RLS-rejected write is a trigger that refuses the insert. The 429 back-off sleep is
replaced so the retry cases run at once, as the TS's fake timers did.
"""

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, get_args

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.api_schemas.enums import CurrencySchema
from api.common.dates import today_iso_stockholm
from api.common.shared_types import CURRENCIES, FOREIGN_CURRENCIES
from api.common.zod import safe_parse
from api.currency import riksbanken
from api.currency.riksbanken import fetch_exchange_rate, fetch_latest_rate, fetch_multiple_rates, fetch_rate_range, read_cached_rate
from api.currency.riksbanken_currencies import RIKSBANKEN_CURRENCIES
from api.tests.ledger.conftest import refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def response(status: int, body: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
  content = body if isinstance(body, str) else json.dumps(body) if body is not None else ""
  return httpx.Response(status, content=content.encode(), headers=headers)


class FakeFetch:
  """A queue of answers (an httpx.Response or an exception to raise), or `by_series` for concurrent requests."""

  def __init__(self) -> None:
    self.queue: list[Any] = []
    self.by_series: dict[str, Any] = {}
    self.default: Any = None
    self.urls: list[str] = []

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    self.urls.append(url)
    answer: Any
    series = next((s for s in self.by_series if f"/{s}" in url), None)
    if series is not None:
      answer = self.by_series[series]
    elif self.queue:
      answer = self.queue.pop(0)
    else:
      answer = self.default
    if answer is None:
      raise AssertionError(f"unexpected fetch {url}")
    if isinstance(answer, BaseException):
      raise answer
    return answer


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch) -> FakeFetch:
  fake = FakeFetch()
  monkeypatch.setattr(fetch_module, "fetch", fake)
  return fake


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
  slept: list[float] = []

  async def no_wait(delay: float) -> None:
    slept.append(delay)

  monkeypatch.setattr(riksbanken.asyncio, "sleep", no_wait)
  return slept


class TestFetchExchangeRate:
  async def test_returns_rate_1_for_sek_without_fetching(self, fetch: FakeFetch) -> None:
    result = await fetch_exchange_rate("SEK")
    assert result is not None
    assert (result["currency"], result["rate"]) == ("SEK", 1)
    assert DAY.match(result["date"])
    assert fetch.urls == []

  async def test_without_a_date_reads_the_swedish_day_the_rate_cache_keys_on(self, fetch: FakeFetch, monkeypatch: pytest.MonkeyPatch) -> None:
    # 00:30 in Stockholm on 2 March is still 1 March in UTC: the rate is read for the Swedish day (exchangeRateDate).
    just_after_midnight = datetime(2026, 3, 1, 23, 30, tzinfo=UTC)
    monkeypatch.setattr(riksbanken, "today_iso_stockholm", lambda: today_iso_stockholm(just_after_midnight))
    monkeypatch.setattr(riksbanken, "utc_today", lambda: "2026-03-01")
    assert riksbanken.exchange_rate_date() == "2026-03-02"
    assert riksbanken.exchange_rate_date("2025-01-15") == "2025-01-15"
    fetch.queue.append(response(200, [{"value": "11.42", "date": "2026-03-02"}]))
    assert await fetch_exchange_rate("EUR") == {"currency": "EUR", "rate": D("11.42"), "date": "2026-03-02"}
    assert fetch.urls[0].endswith("/2026-03-02/2026-03-02")

  async def test_fetches_chf_from_the_sekchfpmi_series(self, fetch: FakeFetch) -> None:
    fetch.queue.append(response(200, [{"value": "11.88", "date": "2025-01-15"}]))
    assert await fetch_exchange_rate("CHF", "2025-01-15") == {"currency": "CHF", "rate": D("11.88"), "date": "2025-01-15"}
    assert "SEKCHFPMI" in fetch.urls[0]

  async def test_parses_eur_rate_from_api_response(self, fetch: FakeFetch) -> None:
    fetch.queue.append(response(200, [{"value": "11.42", "date": "2025-01-15"}]))
    assert await fetch_exchange_rate("EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}

  async def test_returns_null_on_fetch_error_never_a_hardcoded_rate_on_the_booking_path(self, fetch: FakeFetch) -> None:
    fetch.queue.append(httpx.ConnectError("Network error"))
    assert await fetch_exchange_rate("EUR") is None

  async def test_tries_fallback_url_when_primary_returns_404(self, fetch: FakeFetch) -> None:
    fetch.queue += [
      response(404, "Not Found"),
      response(200, [{"value": "10.80", "date": "2025-01-13"}, {"value": "10.85", "date": "2025-01-14"}]),
    ]
    assert await fetch_exchange_rate("USD", "2025-01-15") == {"currency": "USD", "rate": D("10.85"), "date": "2025-01-14"}

  async def test_retries_once_on_429_and_does_not_fire_the_range_fallback_request(self, fetch: FakeFetch, sleeps: list[float]) -> None:
    fetch.queue += [response(429, "Too Many Requests", {"retry-after": "1"}), response(429, "Too Many Requests")]
    result = await fetch_exchange_rate("EUR", "2025-01-15")
    # Two calls to the SAME single-day URL (initial + retry); the 7-day range endpoint is never hit.
    assert len(fetch.urls) == 2
    assert fetch.urls[0] == fetch.urls[1]
    assert "/2025-01-15/2025-01-15" in fetch.urls[0]
    assert result is None
    assert sleeps == [1.0]

  async def test_recovers_when_the_429_retry_succeeds(self, fetch: FakeFetch, sleeps: list[float]) -> None:
    fetch.queue += [response(429, "Too Many Requests"), response(200, [{"value": "11.42", "date": "2025-01-15"}])]
    assert await fetch_exchange_rate("EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}
    assert sleeps == [0.8]


async def cache_row(session: AsyncSession, currency: str, rate_date: str, rate: str, observation_date: str) -> None:
  await session.execute(
    text("""
      INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source) VALUES (:c, :d, :r, :o, 'riksbanken')
      ON CONFLICT (currency, rate_date) DO UPDATE SET rate = EXCLUDED.rate, observation_date = EXCLUDED.observation_date
    """),
    {"c": currency, "d": date.fromisoformat(rate_date), "r": D(rate), "o": date.fromisoformat(observation_date)},
  )


async def clear_cache(session: AsyncSession, currency: str) -> None:
  await session.execute(text("DELETE FROM exchange_rates WHERE currency = :c"), {"c": currency})


class TestFetchExchangeRateWithTheCache:
  """With the persistent exchange_rates cache (a session passed)."""

  async def test_serves_a_cache_hit_without_touching_riksbanken(self, session: AsyncSession, fetch: FakeFetch) -> None:
    await cache_row(session, "EUR", "2025-01-15", "11.11", "2025-01-15")
    assert await fetch_exchange_rate("EUR", "2025-01-15", session) == {"currency": "EUR", "rate": D("11.11"), "date": "2025-01-15"}
    assert fetch.urls == []

  async def test_writes_a_fetched_rate_into_the_cache(self, session: AsyncSession, fetch: FakeFetch) -> None:
    await clear_cache(session, "EUR")
    fetch.queue.append(response(200, [{"value": "11.42", "date": "2025-01-15"}]))
    assert await fetch_exchange_rate("EUR", "2025-01-15", session) == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}
    row = (
      (await session.execute(text("SELECT currency, rate_date, rate, observation_date, source FROM exchange_rates WHERE currency = 'EUR'"))).mappings().one()
    )
    assert dict(row) == {"currency": "EUR", "rate_date": date(2025, 1, 15), "rate": D("11.42"), "observation_date": date(2025, 1, 15), "source": "riksbanken"}

  async def test_still_returns_the_fetched_rate_when_the_cache_write_is_rejected(self, session: AsyncSession, fetch: FakeFetch) -> None:
    # Accounted: INSERT on exchange_rates was service-role only and RLS answered a resolved { error }. Here the database
    # refuses the insert; the rate must come back anyway.
    await clear_cache(session, "EUR")
    await refuse(session, "exchange_rates", "BEFORE INSERT", "permission denied for table exchange_rates", "42501")
    fetch.queue.append(response(200, [{"value": "11.42", "date": "2025-01-15"}]))
    assert await fetch_exchange_rate("EUR", "2025-01-15", session) == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}

  async def test_falls_back_to_the_most_recent_cached_observation_when_riksbanken_is_down(self, session: AsyncSession, fetch: FakeFetch) -> None:
    await clear_cache(session, "EUR")
    await cache_row(session, "EUR", "2025-01-10", "11.38", "2025-01-10")
    fetch.default = httpx.ConnectError("Network error")
    # An honest, dated observation, not a hardcoded 11.5.
    assert await fetch_exchange_rate("EUR", "2025-01-15", session) == {"currency": "EUR", "rate": D("11.38"), "date": "2025-01-10"}

  async def test_returns_null_when_riksbanken_is_down_and_the_cache_is_empty(self, session: AsyncSession, fetch: FakeFetch) -> None:
    await clear_cache(session, "EUR")
    fetch.default = httpx.ConnectError("Network error")
    assert await fetch_exchange_rate("EUR", "2025-01-15", session) is None


class _ExplodingSession:
  def begin_nested(self) -> Any:
    raise ConnectionRefusedError("connection refused")


class TestReadCachedRate:
  async def test_maps_an_exact_date_cache_row_to_an_exchange_rate(self, session: AsyncSession) -> None:
    await cache_row(session, "EUR", "2025-01-15", "11.25", "2025-01-14")
    # rate is a numeric column: it comes back as a number.
    assert await read_cached_rate(session, "EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.25"), "date": "2025-01-14"}

  async def test_returns_null_when_the_cache_has_no_row_for_the_date(self, session: AsyncSession) -> None:
    await clear_cache(session, "EUR")
    assert await read_cached_rate(session, "EUR", "2025-01-15") is None

  async def test_swallows_thrown_client_errors_and_returns_null(self) -> None:
    assert await read_cached_rate(_ExplodingSession(), "EUR", "2025-01-15") is None  # type: ignore[arg-type]


class TestFetchMultipleRates:
  async def test_returns_map_with_all_requested_currencies(self, fetch: FakeFetch) -> None:
    fetch.by_series = {
      "SEKEURPMI": response(200, [{"value": "11.42", "date": "2025-01-15"}]),
      "SEKUSDPMI": response(200, [{"value": "10.50", "date": "2025-01-15"}]),
    }
    result = await fetch_multiple_rates(["EUR", "USD"])
    assert len(result) == 3  # EUR, USD, + always SEK
    assert result["SEK"]["rate"] == 1
    assert result["EUR"]["rate"] == D("11.42")
    assert result["USD"]["rate"] == D("10.50")

  async def test_handles_partial_failure_returns_fallback_for_failed_currencies(self, fetch: FakeFetch) -> None:
    fetch.by_series = {"SEKEURPMI": response(200, [{"value": "11.42", "date": "2025-01-15"}]), "SEKGBPPMI": httpx.ConnectError("Network error")}
    result = await fetch_multiple_rates(["EUR", "GBP"])
    assert len(result) == 3
    assert result["EUR"]["rate"] == D("11.42")
    assert "GBP" in result
    assert result["GBP"]["rate"] > 0

  async def test_returns_only_sek_when_given_empty_array(self, fetch: FakeFetch) -> None:
    result = await fetch_multiple_rates([])
    assert len(result) == 1
    assert result["SEK"]["rate"] == 1

  async def test_handles_sek_in_the_input_array_without_duplicate_fetch(self, fetch: FakeFetch) -> None:
    fetch.queue.append(response(200, [{"value": "11.42", "date": "2025-01-15"}]))
    result = await fetch_multiple_rates(["SEK", "EUR"])
    assert len(result) == 2
    assert result["SEK"]["rate"] == 1
    assert result["EUR"]["rate"] == D("11.42")
    assert len(fetch.urls) == 1


class TestFetchRateRange:
  async def test_returns_sorted_array_of_rates(self, fetch: FakeFetch) -> None:
    fetch.queue.append(
      response(200, [{"value": "11.40", "date": "2025-01-13"}, {"value": "11.45", "date": "2025-01-15"}, {"value": "11.42", "date": "2025-01-14"}])
    )
    result = await fetch_rate_range("EUR", "2025-01-13", "2025-01-15")
    assert [r["date"] for r in result] == ["2025-01-13", "2025-01-14", "2025-01-15"]

  async def test_returns_rate_1_for_sek(self, fetch: FakeFetch) -> None:
    result = await fetch_rate_range("SEK", "2025-01-13", "2025-01-15")
    assert len(result) == 1
    assert result[0]["rate"] == 1
    assert fetch.urls == []

  async def test_returns_empty_array_on_error(self, fetch: FakeFetch) -> None:
    fetch.queue.append(httpx.ConnectError("Network error"))
    assert await fetch_rate_range("EUR", "2025-01-13", "2025-01-15") == []

  async def test_returns_empty_array_on_non_200_response(self, fetch: FakeFetch) -> None:
    fetch.queue.append(response(404, "Not Found"))
    assert await fetch_rate_range("EUR", "2025-01-13", "2025-01-15") == []


class TestFetchLatestRate:
  async def test_returns_the_last_item_from_api_response(self, fetch: FakeFetch) -> None:
    fetch.queue.append(
      response(200, [{"value": "11.40", "date": "2025-01-13"}, {"value": "11.42", "date": "2025-01-14"}, {"value": "11.45", "date": "2025-01-15"}])
    )
    assert await fetch_latest_rate("EUR") == {"currency": "EUR", "rate": D("11.45"), "date": "2025-01-15"}

  async def test_returns_rate_1_for_sek(self, fetch: FakeFetch) -> None:
    result = await fetch_latest_rate("SEK")
    assert result is not None
    assert (result["currency"], result["rate"]) == ("SEK", 1)
    assert DAY.match(result["date"])
    assert fetch.urls == []

  async def test_returns_fallback_on_error(self, fetch: FakeFetch) -> None:
    fetch.queue.append(httpx.ConnectError("Network error"))
    result = await fetch_latest_rate("EUR")
    assert result is not None
    assert result["currency"] == "EUR"
    assert result["rate"] > 0

  async def test_returns_null_on_empty_api_response(self, fetch: FakeFetch) -> None:
    fetch.queue.append(response(200, []))
    assert await fetch_latest_rate("EUR") is None


class TestCurrencies:
  """currencies.test.ts: the currency set lives in the shared types and in the public.currencies seed; this pins them
  to each other (Accounted read the seed out of supabase/migrations; here it is the migrated table)."""

  async def test_matches_the_public_currencies_seed(self, session: AsyncSession) -> None:
    seeded = set((await session.execute(text("SELECT code FROM currencies"))).scalars())
    assert set(CURRENCIES) == seeded

  async def test_includes_chf(self) -> None:
    assert "CHF" in CURRENCIES
    assert "CHF" in FOREIGN_CURRENCIES
    assert "SEK" not in FOREIGN_CURRENCIES
    assert "CHF" in get_args(CurrencySchema.__value__.__value__)
    assert safe_parse(CurrencySchema, "CHF").success is True

  async def test_includes_cad_riksbanken_series_sekcadpmi(self) -> None:
    assert "CAD" in CURRENCIES
    assert "CAD" in FOREIGN_CURRENCIES
    assert safe_parse(CurrencySchema, "CAD").success is True

  async def test_every_bookable_foreign_currency_has_a_riksbanken_rate_series(self) -> None:
    # The rate set (RIKSBANKEN_CURRENCIES) is wider than the bookable set: a bank row can be in PLN although no
    # invoice can. The other direction must hold, or a currency offered in a dropdown could never reach SEK.
    for currency in FOREIGN_CURRENCIES:
      assert currency in RIKSBANKEN_CURRENCIES, currency
