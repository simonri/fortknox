"""src/lib/currency/__tests__/riksbanken.test.ts at f55bc8614 and src/lib/currency/__tests__/currencies.test.ts.

global.fetch spies become a fake api.common.fetch.fetch: a stand-in for Riksbanken's range endpoint (`Riksbanken`)
or a queue of answers (`FakeFetch`), both recording the URLs. The TS's fake timers are a fake clock on
riksbanken.now_ms, and the retry sleep advances it and records the wait. The caller's client (`userSessionClient`) is
the migrated database: a cached row is a row the test inserts, the TS's recorded filters become rows the look-back
does or does not reach, and an insert RLS refuses is a trigger that refuses it. The service-role writer is the
writer set with set_exchange_rate_cache_writer_for_tests (Fortknox's default writes through the caller's session,
module docstring of api.currency.riksbanken).
"""

import json
import math
import re
from collections.abc import Iterator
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
from api.currency.riksbanken import (
  fetch_exchange_rate,
  is_exchange_rate_temporarily_unavailable,
  read_cached_rate,
  reset_exchange_rate_state_for_tests,
  set_exchange_rate_cache_writer_for_tests,
)
from api.currency.riksbanken_currencies import RIKSBANKEN_CURRENCIES
from api.money import from_double
from api.tests.ledger.conftest import refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DAY_MS = 86_400_000


@pytest.fixture(autouse=True)
def fresh_state() -> Iterator[None]:
  # The lookup keeps a per-process memo of fetched years and a cool-off after a refusal: both start empty.
  reset_exchange_rate_state_for_tests()
  yield
  reset_exchange_rate_state_for_tests()


class Clock:
  """Date.now() and setTimeout under vi.useFakeTimers: the retry's wait advances the clock and is recorded."""

  def __init__(self) -> None:
    self.now = float(datetime(2026, 12, 1, tzinfo=UTC).timestamp() * 1000)
    self.sleeps: list[float] = []

  def advance(self, ms: float) -> None:
    self.now += ms


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  fake = Clock()

  async def sleep(delay: float) -> None:
    fake.sleeps.append(delay)
    fake.advance(delay * 1000)

  monkeypatch.setattr(riksbanken, "now_ms", lambda: fake.now)
  monkeypatch.setattr(riksbanken.asyncio, "sleep", sleep)
  return fake


def add_days(day: str, days: int) -> str:
  return riksbanken.shift_days(day, days)


def response(status: int, body: Any = None, headers: dict[str, str] | None = None) -> httpx.Response:
  content = body if isinstance(body, str) else json.dumps(body) if body is not None else ""
  return httpx.Response(status, content=content.encode(), headers=headers)


def json_response(body: Any) -> httpx.Response:
  return response(200, body)


def published_days(base: float, from_day: str, to_day: str, holidays: tuple[str, ...] = ()) -> list[dict[str, Any]]:
  """Banking days (Monday to Friday, minus holidays) in a range, each with its own rate so a test can tell which day
  answered. The rate is a pure function of the date, so separate range requests agree with each other."""
  days: list[dict[str, Any]] = []
  day = from_day
  while day <= to_day:
    weekday = date.fromisoformat(day).weekday()
    if weekday < 5 and day not in holidays:
      ordinal = round(datetime.fromisoformat(f"{day}T00:00:00+00:00").timestamp() * 1000 / DAY_MS) % 1000
      days.append({"date": day, "value": math.floor((base + ordinal * 0.0011) * 100000 + 0.5) / 100000})
    day = add_days(day, 1)
  return days


def expected_for(days: list[dict[str, Any]], day: str) -> dict[str, Any] | None:
  """What the lookup must answer for a date: that day, or the latest earlier one within 7 days."""
  earliest = add_days(day, -7)
  candidates = [d for d in days if earliest <= d["date"] <= day]
  return candidates[-1] if candidates else None


def rate_of(day: dict[str, Any]) -> Decimal:
  return from_double(day["value"])


_RANGE = re.compile(r"/Observations/SEK([A-Z]{3})PMI/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})$")


class Riksbanken:
  """Answers `/Observations/SEK<code>PMI/<from>/<to>` like the real API: the published days in the range as JSON, or
  an empty 204."""

  def __init__(self, base: dict[str, float] | None, published_through: str, holidays: tuple[str, ...]) -> None:
    self.base = base or {}
    self.published_through = published_through
    self.holidays = holidays
    self.requests: list[str] = []

  def series(self, currency: str) -> list[dict[str, Any]]:
    return published_days(self.base.get(currency, 10), "2023-12-01", self.published_through, self.holidays)

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    self.requests.append(url)
    match = _RANGE.search(url)
    if not match:
      return response(404, "Not Found")
    currency, from_day, to_day = match.groups()
    days = [d for d in self.series(currency) if from_day <= d["date"] <= to_day]
    return json_response(days) if days else response(204)


@pytest.fixture
def stub_riksbanken(monkeypatch: pytest.MonkeyPatch) -> Any:
  def install(base: dict[str, float] | None = None, published_through: str = "2026-12-31", holidays: tuple[str, ...] = ()) -> Riksbanken:
    stub = Riksbanken(base, published_through, holidays)
    monkeypatch.setattr(fetch_module, "fetch", stub)
    return stub

  return install


class FakeFetch:
  """mockResolvedValueOnce / mockResolvedValue: a queue of answers (an httpx.Response or an exception to raise), then
  the default."""

  def __init__(self) -> None:
    self.queue: list[Any] = []
    self.default: Any = None
    self.urls: list[str] = []
    self.inits: list[Any] = []

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    self.urls.append(url)
    self.inits.append(init)
    answer = self.queue.pop(0) if self.queue else self.default
    if answer is None:
      raise AssertionError(f"unexpected fetch {url}")
    if isinstance(answer, BaseException):
      raise answer
    if isinstance(answer, httpx.Response):
      # A mockResolvedValue answers every call with a fresh copy of the same response.
      return httpx.Response(answer.status_code, content=answer.content, headers=answer.headers)
    return answer


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch) -> FakeFetch:
  fake = FakeFetch()
  monkeypatch.setattr(fetch_module, "fetch", fake)
  return fake


async def clear_cache(session: AsyncSession, currency: str) -> None:
  await session.execute(text("DELETE FROM exchange_rates WHERE currency = :c"), {"c": currency})


async def cache_row(session: AsyncSession, currency: str, rate_date: str, rate: Any, observation_date: str, fetched_at: str | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source, fetched_at)
      VALUES (:c, :d, :r, :o, 'riksbanken', COALESCE(CAST(:f AS timestamptz), now()))
    """),
    {
      "c": currency,
      "d": date.fromisoformat(rate_date),
      "r": D(str(rate)),
      "o": date.fromisoformat(observation_date),
      "f": datetime.fromisoformat(fetched_at) if fetched_at else None,
    },
  )


async def stored(session: AsyncSession, currency: str) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT rate_date, rate, observation_date FROM exchange_rates WHERE currency = :c ORDER BY rate_date"), {"c": currency})
  return [{"rate_date": r.rate_date.isoformat(), "rate": r.rate, "observation_date": r.observation_date.isoformat()} for r in rows]


async def user_session(session: AsyncSession, currency: str, *, refuse_insert: bool = False) -> AsyncSession:
  """A caller's client: exchange_rates can be read; with refuse_insert, a write is refused (RLS in Accounted)."""
  await clear_cache(session, currency)
  if refuse_insert:
    await refuse(session, "exchange_rates", "BEFORE INSERT", "permission denied for table exchange_rates", "42501")
  return session


class Writer:
  """The service-role writer, recording what it is asked to store (and, with `through`, storing it with the default
  writer, so a later read sees the row)."""

  def __init__(self, raises: BaseException | None = None, through: bool = False) -> None:
    self.rows: list[dict[str, Any]] = []
    self.raises = raises
    self.through = through

  async def __call__(self, session: AsyncSession, row: Any) -> None:
    self.rows.append(dict(row))
    if self.raises is not None:
      raise self.raises
    if self.through:
      await riksbanken._session_cache_writer(session, row)


def service_writer(raises: BaseException | None = None, through: bool = False) -> Writer:
  writer = Writer(raises, through)
  set_exchange_rate_cache_writer_for_tests(writer)
  return writer


class TestFetchExchangeRate:
  async def test_returns_rate_1_for_sek_without_fetching(self, fetch: FakeFetch) -> None:
    result = await fetch_exchange_rate("SEK")
    assert result is not None
    assert (result["currency"], result["rate"]) == ("SEK", 1)
    assert DAY.match(result["date"])
    assert fetch.urls == []

  async def test_asks_for_the_whole_calendar_year_of_the_currency_in_one_range_request(self, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken(base={"EUR": 11})
    result = await fetch_exchange_rate("EUR", "2025-01-15")
    day = expected_for(stub.series("EUR"), "2025-01-15")
    assert day is not None and day["date"] == "2025-01-15"
    assert result == {"currency": "EUR", "rate": rate_of(day), "date": "2025-01-15"}
    # Seven days before 1 January (so the first days of the year can look back) to seven days after 31 December (so
    # the last days get a later observation).
    assert stub.requests == ["https://api.riksbank.se/swea/v1/Observations/SEKEURPMI/2024-12-25/2026-01-07"]

  async def test_parses_a_rate_that_arrives_as_a_string(self, fetch: FakeFetch) -> None:
    fetch.queue.append(json_response([{"value": "11.42", "date": "2025-01-15"}]))
    assert await fetch_exchange_rate("EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}

  async def test_never_sends_the_request_through_a_shared_http_cache(self, fetch: FakeFetch) -> None:
    # One URL answers for a whole year: a stale copy would resolve yesterday from a response fetched before
    # yesterday's rate existed.
    fetch.queue.append(json_response([{"value": 11.42, "date": "2025-01-15"}]))
    await fetch_exchange_rate("EUR", "2025-01-15")
    assert fetch.inits[0]["cache"] == "no-store"

  async def test_without_a_date_reads_the_swedish_day_the_rate_cache_keys_on(self, fetch: FakeFetch, monkeypatch: pytest.MonkeyPatch) -> None:
    # 00:30 in Stockholm on 2 March is still 1 March in UTC: the rate is read for the Swedish day (exchangeRateDate).
    just_after_midnight = datetime(2026, 3, 1, 23, 30, tzinfo=UTC)
    monkeypatch.setattr(riksbanken, "today_iso_stockholm", lambda: today_iso_stockholm(just_after_midnight))
    assert riksbanken.exchange_rate_date() == "2026-03-02"
    assert riksbanken.exchange_rate_date("2025-01-15") == "2025-01-15"
    fetch.queue.append(json_response([{"value": "11.40", "date": "2026-02-27"}, {"value": "11.42", "date": "2026-03-02"}]))
    assert await fetch_exchange_rate("EUR") == {"currency": "EUR", "rate": D("11.42"), "date": "2026-03-02"}


BATCH_DATES = [add_days("2025-01-04", i * 19) for i in range(18)]
"""18 dates spread over 2025, weekends and holidays among them."""


class TestABatchOfRowsOverDifferentDates:
  """Issue: a batch made one request per row and was rate-limited."""

  async def test_makes_one_request_for_18_rows_in_one_currency_and_each_row_gets_its_own_date(self, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken(base={"USD": 10})
    results = [await fetch_exchange_rate("USD", day) for day in BATCH_DATES]
    assert len(stub.requests) == 1
    seen: set[Decimal] = set()
    for day, result in zip(BATCH_DATES, results, strict=True):
      expected = expected_for(stub.series("USD"), day)
      assert expected is not None
      assert result == {"currency": "USD", "rate": rate_of(expected), "date": expected["date"]}, day
      seen.add(result["rate"])
    # Not one rate stamped on every row: the dates differ, so do the rates.
    assert len(seen) > 10

  async def test_bounds_the_requests_by_currencies_times_years_not_by_rows(self, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken(base={"USD": 10, "EUR": 11})
    for day in [*BATCH_DATES, *(d.replace("2025", "2024") for d in BATCH_DATES)]:
      assert await fetch_exchange_rate("USD", day) is not None, day
      assert await fetch_exchange_rate("EUR", day) is not None, day
    # 72 lookups, 4 requests: USD 2025, EUR 2025, USD 2024, EUR 2024.
    assert len(stub.requests) == 4

  async def test_shares_one_request_between_lookups_that_run_at_the_same_time(self, stub_riksbanken: Any) -> None:
    import asyncio

    # Ingest resolves four (currency, date) pairs at once.
    stub = stub_riksbanken()
    results = await asyncio.gather(*(fetch_exchange_rate("USD", day) for day in BATCH_DATES))
    assert len(stub.requests) == 1
    assert all(result is not None for result in results)

  async def test_still_makes_one_request_when_the_cache_is_empty_and_can_be_read_but_not_written(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    # The reported setup: no bank feed, exchange_rates empty, rows approved with a user session.
    stub = stub_riksbanken()
    client = await user_session(session, "USD", refuse_insert=True)
    for day in BATCH_DATES:
      assert await fetch_exchange_rate("USD", day, client) is not None, day
    assert len(stub.requests) == 1


class TestADateWithoutAnObservation:
  async def test_takes_friday_for_a_saturday_and_a_sunday(self, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken()
    friday = expected_for(stub.series("USD"), "2025-03-14")
    assert friday is not None and friday["date"] == "2025-03-14"
    assert await fetch_exchange_rate("USD", "2025-03-15") == {"currency": "USD", "rate": rate_of(friday), "date": "2025-03-14"}
    assert await fetch_exchange_rate("USD", "2025-03-16") == {"currency": "USD", "rate": rate_of(friday), "date": "2025-03-14"}

  async def test_takes_the_last_observation_before_a_run_of_holidays(self, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken(holidays=("2025-12-24", "2025-12-25", "2025-12-26"))
    before = expected_for(stub.series("USD"), "2025-12-23")
    assert before is not None
    # Wednesday to Sunday without an observation: five days back at most.
    for day in ["2025-12-24", "2025-12-25", "2025-12-26", "2025-12-27", "2025-12-28"]:
      assert await fetch_exchange_rate("USD", day) == {"currency": "USD", "rate": rate_of(before), "date": "2025-12-23"}, day

  async def test_looks_back_across_the_turn_of_the_year(self, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken(holidays=("2024-12-31", "2025-01-01"))
    before = expected_for(stub.series("USD"), "2024-12-30")
    assert before is not None
    assert await fetch_exchange_rate("USD", "2025-01-01") == {"currency": "USD", "rate": rate_of(before), "date": "2024-12-30"}
    assert len(stub.requests) == 1

  async def test_looks_back_seven_days_and_no_further(self, fetch: FakeFetch) -> None:
    fetch.default = json_response([{"value": 10.5, "date": "2025-05-02"}])
    # Exactly seven days after the only observation: still answered.
    assert await fetch_exchange_rate("USD", "2025-05-09") == {"currency": "USD", "rate": D("10.5"), "date": "2025-05-02"}
    # Eight days after: that observation is not this date's rate.
    assert await fetch_exchange_rate("USD", "2025-05-10") is None

  async def test_returns_null_not_a_made_up_rate_when_riksbanken_has_nothing_for_the_year(self, fetch: FakeFetch) -> None:
    fetch.default = response(204)
    assert await fetch_exchange_rate("USD", "2025-05-10") is None
    # A rate that does not exist is not a temporary state: nothing to wait for.
    assert is_exchange_rate_temporarily_unavailable("USD") is False
    # And the empty answer is remembered, so the next row does not ask again.
    assert await fetch_exchange_rate("USD", "2025-06-10") is None
    assert len(fetch.urls) == 1


class TestWhenRiksbankenRateLimitsOrFails:
  """Riksbanken's rate limit (HTTP 429) and outages."""

  async def test_waits_out_a_short_retry_after_and_retries_once_the_row_gets_its_rate(self, fetch: FakeFetch, clock: Clock) -> None:
    fetch.queue += [response(429, "Rate limit is exceeded", {"retry-after": "2"}), json_response([{"value": 11.42, "date": "2025-01-15"}])]
    assert await fetch_exchange_rate("EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}
    # The whole two seconds, then the retry.
    assert clock.sleeps == [2.0]
    assert len(fetch.urls) == 2
    assert is_exchange_rate_temporarily_unavailable("EUR") is False

  async def test_retries_once_after_a_429_without_a_retry_after_header(self, fetch: FakeFetch, clock: Clock) -> None:
    fetch.queue += [response(429, "Too Many Requests"), json_response([{"value": 11.42, "date": "2025-01-15"}])]
    assert await fetch_exchange_rate("EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.42"), "date": "2025-01-15"}
    assert clock.sleeps == [0.8]
    assert len(fetch.urls) == 2

  async def test_retries_a_5xx_once_and_then_gives_up_for_a_moment(self, fetch: FakeFetch) -> None:
    fetch.default = response(502, "Bad Gateway")
    assert await fetch_exchange_rate("EUR", "2025-01-15") is None
    assert len(fetch.urls) == 2
    assert is_exchange_rate_temporarily_unavailable("EUR") is True

  async def test_does_not_wait_out_or_retry_a_long_retry_after_and_the_rest_of_the_batch_fails_fast(self, fetch: FakeFetch, clock: Clock) -> None:
    fetch.default = response(429, "Rate limit is exceeded", {"retry-after": "54"})
    # No wait: the answer must not depend on one.
    assert await fetch_exchange_rate("USD", "2025-07-29") is None
    assert clock.sleeps == []
    assert len(fetch.urls) == 1
    assert is_exchange_rate_temporarily_unavailable("USD") is True
    # Fifteen more rows, other dates and another currency: no request each, no five seconds each.
    for i in range(15):
      assert await fetch_exchange_rate("USD" if i % 2 else "EUR", add_days("2024-03-01", i * 9)) is None
    assert len(fetch.urls) == 1
    assert clock.sleeps == []

  async def test_is_not_a_permanent_refusal_the_same_lookup_works_once_the_wait_has_passed(self, fetch: FakeFetch, clock: Clock) -> None:
    fetch.queue.append(response(429, "Rate limit is exceeded", {"retry-after": "54"}))
    fetch.default = json_response([{"value": 9.87, "date": "2025-07-29"}])
    assert await fetch_exchange_rate("USD", "2025-07-29") is None

    clock.advance(53_000)
    assert is_exchange_rate_temporarily_unavailable("USD") is True
    clock.advance(1_000)
    assert is_exchange_rate_temporarily_unavailable("USD") is False

    assert await fetch_exchange_rate("USD", "2025-07-29") == {"currency": "USD", "rate": D("9.87"), "date": "2025-07-29"}
    assert len(fetch.urls) == 2

  async def test_caps_the_wait_it_remembers_at_one_minute(self, fetch: FakeFetch, clock: Clock) -> None:
    fetch.default = response(429, "Rate limit is exceeded", {"retry-after": "86400"})
    await fetch_exchange_rate("USD", "2025-07-29")
    clock.advance(60_000)
    assert is_exchange_rate_temporarily_unavailable("USD") is False

  async def test_returns_null_on_a_network_error_never_a_hardcoded_rate_never_1(self, fetch: FakeFetch) -> None:
    fetch.queue.append(httpx.ConnectError("Network error"))
    assert await fetch_exchange_rate("EUR", "2025-01-15") is None
    assert is_exchange_rate_temporarily_unavailable("EUR") is True

  async def test_falls_back_to_a_cached_observation_within_the_look_back(self, session: AsyncSession, fetch: FakeFetch) -> None:
    fetch.default = httpx.ConnectError("Network error")
    client = await user_session(session, "EUR")
    await cache_row(client, "EUR", "2025-01-10", "11.38", "2025-01-10")
    # An honest, dated observation: not a hardcoded 11.5.
    assert await fetch_exchange_rate("EUR", "2025-01-15", client) == {"currency": "EUR", "rate": D("11.38"), "date": "2025-01-10"}

    # Bounded like a live answer (rate_date on or before the date, observation_date from 2025-01-08): an observation
    # more than seven days before the date is another period's rate and must not be booked.
    await clear_cache(client, "EUR")
    await cache_row(client, "EUR", "2025-01-07", "11.30", "2025-01-07")
    await cache_row(client, "EUR", "2025-01-16", "11.50", "2025-01-16")
    assert await fetch_exchange_rate("EUR", "2025-01-15", client) is None
    await cache_row(client, "EUR", "2025-01-08", "11.33", "2025-01-08")
    assert await fetch_exchange_rate("EUR", "2025-01-15", client) == {"currency": "EUR", "rate": D("11.33"), "date": "2025-01-08"}

  async def test_returns_null_when_riksbanken_is_down_and_the_cache_has_nothing_recent(self, session: AsyncSession, fetch: FakeFetch) -> None:
    fetch.default = httpx.ConnectError("Network error")
    client = await user_session(session, "EUR")
    assert await fetch_exchange_rate("EUR", "2025-01-15", client) is None


class TestWithTheExchangeRatesCache:
  """The shared exchange_rates cache (a session passed)."""

  async def test_serves_a_cache_hit_without_touching_riksbanken(self, session: AsyncSession, fetch: FakeFetch) -> None:
    client = await user_session(session, "EUR")
    await cache_row(client, "EUR", "2025-01-15", "11.11", "2025-01-15")
    # Another date's row is not this lookup's.
    await cache_row(client, "EUR", "2025-01-14", "11.99", "2025-01-14")
    assert await fetch_exchange_rate("EUR", "2025-01-15", client) == {"currency": "EUR", "rate": D("11.11"), "date": "2025-01-15"}
    assert fetch.urls == []

  async def test_writes_a_fetched_rate_with_the_service_role_writer_never_with_the_client_the_caller_holds(
    self, session: AsyncSession, stub_riksbanken: Any
  ) -> None:
    stub_riksbanken(base={"EUR": 11})
    client = await user_session(session, "EUR")
    writer = service_writer()

    result = await fetch_exchange_rate("EUR", "2025-01-15", client)

    assert result is not None
    assert await stored(client, "EUR") == []
    assert len(writer.rows) == 1
    fetched_at = writer.rows[0].pop("fetched_at")
    assert re.match(r"^\d{4}-\d{2}-\d{2}T", fetched_at)
    assert writer.rows == [{"currency": "EUR", "rate_date": "2025-01-15", "rate": result["rate"], "observation_date": "2025-01-15", "source": "riksbanken"}]

  async def test_stores_a_weekend_under_its_own_date_with_the_observation_that_answered_it(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    stub_riksbanken()
    writer = service_writer()
    await fetch_exchange_rate("USD", "2025-03-16", await user_session(session, "USD"))
    assert len(writer.rows) == 1
    assert (writer.rows[0]["rate_date"], writer.rows[0]["observation_date"]) == ("2025-03-16", "2025-03-14")

  async def test_fills_the_cache_row_by_row_through_a_batch_from_one_request(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    stub = stub_riksbanken()
    writer = service_writer()
    client = await user_session(session, "USD")
    dates = ["2025-02-03", "2025-04-17", "2025-07-29", "2025-09-30"]
    for day in dates:
      await fetch_exchange_rate("USD", day, client)
    assert len(stub.requests) == 1
    assert [row["rate_date"] for row in writer.rows] == dates

  async def test_does_not_store_a_date_riksbanken_has_not_published_on_or_past_yet(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    # Thursday is the latest published day. Friday (today, before publication) resolves to Thursday, but storing that
    # would answer Friday with Thursday's rate for every company.
    stub_riksbanken(published_through="2025-06-12")
    writer = service_writer()
    client = await user_session(session, "USD")

    friday = await fetch_exchange_rate("USD", "2025-06-13", client)
    next_week = await fetch_exchange_rate("USD", "2025-06-18", client)

    assert friday is not None and friday["date"] == "2025-06-12"
    assert next_week is not None and next_week["date"] == "2025-06-12"
    assert writer.rows == []

    # The published day itself is settled and is stored.
    await fetch_exchange_rate("USD", "2025-06-12", client)
    assert [row["rate_date"] for row in writer.rows] == ["2025-06-12"]

  async def test_still_returns_the_rate_when_the_cache_write_fails(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    # The default writer, refused by the database.
    stub_riksbanken()
    result = await fetch_exchange_rate("USD", "2025-03-14", await user_session(session, "USD", refuse_insert=True))
    assert result is not None and (result["currency"], result["date"]) == ("USD", "2025-03-14")

  async def test_still_returns_the_rate_when_the_cache_writer_throws(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    stub_riksbanken()
    service_writer(raises=ConnectionRefusedError("connection refused"))
    result = await fetch_exchange_rate("USD", "2025-03-14", await user_session(session, "USD"))
    assert result is not None and (result["currency"], result["date"]) == ("USD", "2025-03-14")

  async def test_still_returns_the_rate_when_no_service_role_writer_is_configured(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    stub_riksbanken()
    set_exchange_rate_cache_writer_for_tests(None)
    client = await user_session(session, "USD")
    result = await fetch_exchange_rate("USD", "2025-03-14", client)
    assert result is not None and (result["currency"], result["date"]) == ("USD", "2025-03-14")
    assert await stored(client, "USD") == []

  async def test_neither_reads_nor_writes_the_cache_when_no_client_is_passed_dry_runs_rely_on_it(self, stub_riksbanken: Any) -> None:
    stub_riksbanken()
    writer = service_writer()
    result = await fetch_exchange_rate("USD", "2025-03-14")
    assert result is not None and (result["currency"], result["date"]) == ("USD", "2025-03-14")
    assert writer.rows == []


class TestACachedRowWithAnEarlierDaysObservation:
  """crm#1740: a row stored before its date was published."""

  async def test_looks_the_date_up_again_when_the_row_was_fetched_on_the_date_and_replaces_it_with_the_dates_own_rate(
    self, session: AsyncSession, stub_riksbanken: Any
  ) -> None:
    # Stored before 2026-10-11 by a lookup on Thursday morning, before Thursday's rate existed: Wednesday's observation
    # under Thursday.
    stub = stub_riksbanken()
    writer = service_writer(through=True)
    client = await user_session(session, "USD")
    await cache_row(client, "USD", "2025-09-04", "9.99", "2025-09-03", "2025-09-04T03:00:00+00:00")
    thursday = expected_for(stub.series("USD"), "2025-09-04")
    assert thursday is not None and thursday["date"] == "2025-09-04"

    result = await fetch_exchange_rate("USD", "2025-09-04", client)

    assert result == {"currency": "USD", "rate": rate_of(thursday), "date": "2025-09-04"}
    assert len(stub.requests) == 1
    assert [(r["rate_date"], r["rate"], r["observation_date"]) for r in writer.rows] == [("2025-09-04", rate_of(thursday), "2025-09-04")]
    # A settled answer replaces the row in place.
    assert await stored(client, "USD") == [{"rate_date": "2025-09-04", "rate": rate_of(thursday), "observation_date": "2025-09-04"}]

  async def test_replaces_a_row_stored_for_a_date_ahead_of_its_lookup(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    # An invoice dated Friday, created on Tuesday: Tuesday's rate stored under Friday.
    stub = stub_riksbanken()
    writer = service_writer()
    client = await user_session(session, "USD")
    await cache_row(client, "USD", "2025-06-13", "9.99", "2025-06-10", "2025-06-10T15:00:00+00:00")
    friday = expected_for(stub.series("USD"), "2025-06-13")
    assert friday is not None

    assert await fetch_exchange_rate("USD", "2025-06-13", client) == {"currency": "USD", "rate": rate_of(friday), "date": "2025-06-13"}
    assert [(r["rate_date"], r["observation_date"]) for r in writer.rows] == [("2025-06-13", "2025-06-13")]

  async def test_serves_a_weekend_fetched_after_it_from_the_cache_without_asking_riksbanken(self, session: AsyncSession, fetch: FakeFetch) -> None:
    writer = service_writer()
    client = await user_session(session, "USD")
    await cache_row(client, "USD", "2025-03-15", "10.42", "2025-03-14", "2025-03-17T15:30:00+00:00")
    assert await fetch_exchange_rate("USD", "2025-03-15", client) == {"currency": "USD", "rate": D("10.42"), "date": "2025-03-14"}
    assert fetch.urls == []
    assert writer.rows == []

  async def test_serves_a_holiday_fetched_after_it_from_the_cache_without_asking_riksbanken(self, session: AsyncSession, fetch: FakeFetch) -> None:
    # A Friday holiday answers with Thursday's rate: the legitimate look-back.
    client = await user_session(session, "USD")
    await cache_row(client, "USD", "2025-06-06", "10.37", "2025-06-05", "2025-06-09T05:00:00+00:00")
    assert await fetch_exchange_rate("USD", "2025-06-06", client) == {"currency": "USD", "rate": D("10.37"), "date": "2025-06-05"}
    assert fetch.urls == []

  async def test_confirms_a_holiday_fetched_on_the_day_itself_same_rate_the_row_stored_again_as_settled(
    self, session: AsyncSession, stub_riksbanken: Any
  ) -> None:
    # Fetched on the holiday, so the row cannot tell a holiday from a day not yet published. Riksbanken has nothing for
    # the day: the previous banking day stands, and the rewrite (a fresh fetched_at) means it is served from the cache
    # from now on.
    stub = stub_riksbanken(holidays=("2025-06-06",))
    writer = service_writer(through=True)
    thursday = expected_for(stub.series("USD"), "2025-06-05")
    assert thursday is not None
    client = await user_session(session, "USD")
    await cache_row(client, "USD", "2025-06-06", rate_of(thursday), "2025-06-05", "2025-06-06T07:00:00+00:00")

    holiday = await fetch_exchange_rate("USD", "2025-06-06", client)

    assert holiday == {"currency": "USD", "rate": rate_of(thursday), "date": "2025-06-05"}
    assert [(r["rate_date"], r["rate"], r["observation_date"]) for r in writer.rows] == [("2025-06-06", rate_of(thursday), "2025-06-05")]
    assert await read_cached_rate(client, "USD", "2025-06-06") == holiday

  async def test_neither_trusts_nor_replaces_the_row_while_the_date_is_still_unpublished(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    # Thursday is the latest published day and the row is for Friday: the live answer is Thursday too, and nothing is
    # stored yet.
    stub_riksbanken(published_through="2025-06-12")
    writer = service_writer()
    client = await user_session(session, "USD")
    await cache_row(client, "USD", "2025-06-13", "9.99", "2025-06-11", "2025-06-13T03:00:00+00:00")

    friday = await fetch_exchange_rate("USD", "2025-06-13", client)

    assert friday is not None and friday["date"] == "2025-06-12"
    assert friday["rate"] != D("9.99")
    assert writer.rows == []


class RecordingLog:
  def __init__(self) -> None:
    self.calls: dict[str, list[tuple[Any, dict[str, Any]]]] = {"info": [], "warning": [], "error": []}

  def __getattr__(self, level: str) -> Any:
    def record(*args: Any, **kwargs: Any) -> None:
      self.calls.setdefault(level, []).append((args, kwargs))

    return record


class _UntouchableSession:
  def __init__(self) -> None:
    self.touched = False

  def __getattr__(self, name: str) -> Any:
    self.touched = True
    raise AssertionError(f"the session was used: {name}")


class TestCurrencyCoverage:
  """Issue: rates for every currency Riksbanken publishes."""

  @pytest.mark.parametrize("currency", ["EUR", "USD", "GBP", "NOK", "DKK", "CHF", "CAD", "PLN", "AUD", "JPY", "CZK", "HUF", "NZD", "ZAR"])
  async def test_fetches_the_currency_from_its_sek_code_pmi_series(self, stub_riksbanken: Any, currency: str) -> None:
    stub = stub_riksbanken()
    result = await fetch_exchange_rate(currency, "2025-01-15")
    assert result is not None and (result["currency"], result["date"]) == (currency, "2025-01-15")
    assert f"/Observations/SEK{currency}PMI/" in stub.requests[0]

  async def test_keeps_a_rate_far_below_1_as_published_sek_per_one_unit_no_scaling(self, fetch: FakeFetch) -> None:
    fetch.queue.append(json_response([{"value": 0.06297, "date": "2025-01-15"}]))
    assert await fetch_exchange_rate("JPY", "2025-01-15") == {"currency": "JPY", "rate": D("0.06297"), "date": "2025-01-15"}

  async def test_answers_a_closed_series_for_the_dates_it_was_published(self, stub_riksbanken: Any) -> None:
    # BGN stopped at the end of 2025: earlier rows still get their rate, later ones get none.
    stub_riksbanken(published_through="2025-12-30")
    result = await fetch_exchange_rate("BGN", "2025-11-20")
    assert result is not None and result["date"] == "2025-11-20"
    assert await fetch_exchange_rate("BGN", "2026-03-02") is None

  @pytest.mark.parametrize("currency", ["XXX", "usd", "SEKUSD", "../x", ""])
  async def test_makes_no_request_for_a_code_riksbanken_has_no_series_for(self, fetch: FakeFetch, currency: str) -> None:
    assert await fetch_exchange_rate(currency, "2025-01-15") is None
    assert fetch.urls == []

  @pytest.mark.parametrize("currency", ["ALL", "UAH"])
  async def test_answers_a_real_currency_without_a_riksbanken_series_with_null_and_no_error(
    self, fetch: FakeFetch, monkeypatch: pytest.MonkeyPatch, currency: str
  ) -> None:
    # Albanian lek receipts in the inbox (seen 2026-10-21): every bank match check of one logged an error that paged,
    # for an answer. No request, no cache read.
    log = RecordingLog()
    monkeypatch.setattr(riksbanken, "log", log)
    client = _UntouchableSession()

    assert await fetch_exchange_rate(currency, "2026-08-23", client) is None  # type: ignore[arg-type]

    assert fetch.urls == []
    assert client.touched is False
    assert log.calls["error"] == []
    assert len(log.calls["info"]) == 1
    assert log.calls["info"][0][1] == {"currency": currency}
    assert is_exchange_rate_temporarily_unavailable(currency) is False

  async def test_never_calls_an_unknown_currency_temporarily_unavailable(self, fetch: FakeFetch) -> None:
    fetch.queue.append(httpx.ConnectError("Network error"))
    await fetch_exchange_rate("EUR", "2025-01-15")
    assert is_exchange_rate_temporarily_unavailable("EUR") is True
    assert is_exchange_rate_temporarily_unavailable("XXX") is False

  async def test_lists_codes_that_are_distinct_upper_case_iso_shapes_and_not_sek(self) -> None:
    assert len(set(RIKSBANKEN_CURRENCIES)) == len(RIKSBANKEN_CURRENCIES)
    for code in RIKSBANKEN_CURRENCIES:
      assert re.match(r"^[A-Z]{3}$", code)
    assert "SEK" not in RIKSBANKEN_CURRENCIES


class _ExplodingSession:
  def begin_nested(self) -> Any:
    raise ConnectionRefusedError("connection refused")


class TestReadCachedRate:
  """Exported so the currency.rate route can hit the exchange_rates cache in parallel with its sandbox guard."""

  async def test_maps_an_exact_date_cache_row_to_an_exchange_rate(self, session: AsyncSession) -> None:
    # A Saturday, fetched on Monday: Friday's observation answers it. rate is a numeric column.
    await clear_cache(session, "EUR")
    await cache_row(session, "EUR", "2025-01-18", "11.25", "2025-01-17", "2025-01-20T04:00:00.123456+00:00")
    assert await read_cached_rate(session, "EUR", "2025-01-18") == {"currency": "EUR", "rate": D("11.25"), "date": "2025-01-17"}

  async def test_serves_the_dates_own_observation_whenever_it_was_fetched(self, session: AsyncSession) -> None:
    await clear_cache(session, "EUR")
    await cache_row(session, "EUR", "2025-01-15", "11.3", "2025-01-15", "2025-01-15T15:00:00+00:00")
    assert await read_cached_rate(session, "EUR", "2025-01-15") == {"currency": "EUR", "rate": D("11.3"), "date": "2025-01-15"}

  @pytest.mark.parametrize("fetched_at", ["2025-01-15T03:00:00+00:00", "2025-01-13T12:00:00+00:00"], ids=["on the date", "before the date"])
  async def test_treats_an_earlier_days_observation_fetched_on_or_before_the_date_as_a_miss(self, session: AsyncSession, fetched_at: str) -> None:
    # It may be the day before standing in for a date not published yet (crm#1740).
    await clear_cache(session, "EUR")
    await cache_row(session, "EUR", "2025-01-15", "11.25", "2025-01-14", fetched_at)
    assert await read_cached_rate(session, "EUR", "2025-01-15") is None

  @pytest.mark.parametrize("fetched_at", [None, "not a time"], ids=["without a fetch time", "with an unreadable fetch time"])
  async def test_treats_an_earlier_days_observation_without_a_readable_fetch_time_as_a_miss(self, fetched_at: Any) -> None:
    # exchange_rates.fetched_at is NOT NULL here, so the row the TS mocked cannot be stored: the settled-row check
    # that decides it is asked directly.
    assert riksbanken._is_settled_cache_row("2025-01-15", "2025-01-14", fetched_at) is False

  async def test_treats_an_observation_after_the_date_as_a_miss_it_is_not_that_dates_rate(self, session: AsyncSession) -> None:
    await clear_cache(session, "EUR")
    await cache_row(session, "EUR", "2025-01-15", "11.25", "2025-01-16", "2025-01-20T04:00:00+00:00")
    assert await read_cached_rate(session, "EUR", "2025-01-15") is None

  async def test_returns_null_when_the_cache_has_no_row_for_the_date(self, session: AsyncSession) -> None:
    await clear_cache(session, "EUR")
    assert await read_cached_rate(session, "EUR", "2025-01-15") is None

  async def test_swallows_thrown_client_errors_and_returns_null_best_effort_cache(self) -> None:
    assert await read_cached_rate(_ExplodingSession(), "EUR", "2025-01-15") is None  # type: ignore[arg-type]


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
