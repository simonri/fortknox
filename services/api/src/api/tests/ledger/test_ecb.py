"""Port of src/lib/currency/__tests__/ecb.test.ts (10 cases) against api.currency.ecb. The TS stubbed the global fetch;
here api.common.fetch.fetch is replaced by a fake answering from a queue, as test_riksbanken.py does."""

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.currency.ecb import EcbEuroRate, EcbRateLookup, fetch_ecb_euro_rate, parse_ecb_csv, reset_ecb_rates_for_tests

HEADER = "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE"


def csv(*rows: tuple[str, str]) -> str:
  return "\n".join([HEADER, *(f"EXR.D.SEK.EUR.SP00.A,D,SEK,EUR,SP00,A,{day},{value}" for day, value in rows)])


class FakeFetch:
  """vi.fn(): a queue of answers (an httpx.Response or an exception to raise), then the default; every call recorded."""

  def __init__(self) -> None:
    self.queue: list[Any] = []
    self.default: Any = None
    self.urls: list[str] = []

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    self.urls.append(url)
    answer = self.queue.pop(0) if self.queue else self.default
    if answer is None:
      raise AssertionError(f"unexpected fetch {url}")
    if isinstance(answer, BaseException):
      raise answer
    return httpx.Response(answer.status_code, content=answer.content)


@pytest.fixture
def fetch(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeFetch]:
  reset_ecb_rates_for_tests()
  fake = FakeFetch()
  monkeypatch.setattr(fetch_module, "fetch", fake)
  yield fake
  reset_ecb_rates_for_tests()


def rate(value: str, day: str, currency: str = "SEK") -> EcbEuroRate:
  return EcbEuroRate(currency=currency, rate=Decimal(value), date=day)


class TestParseEcbCsv:
  def test_takes_the_observation_on_the_date(self) -> None:
    assert parse_ecb_csv(csv(("2026-09-30", "11.331"), ("2026-10-01", "11.29")), "SEK", "2026-09-30") == rate("11.331", "2026-09-30")

  def test_takes_the_next_day_of_publication_when_the_date_has_none(self) -> None:
    # A quarter ending on a Sunday.
    assert parse_ecb_csv(csv(("2024-07-02", "11.417"), ("2024-07-01", "11.3675")), "SEK", "2024-06-30") == rate("11.3675", "2024-07-01")

  def test_answers_none_for_an_empty_answer_a_missing_column_or_a_rate_that_is_not_a_number(self) -> None:
    assert parse_ecb_csv("", "SEK", "2026-09-30") is None
    assert parse_ecb_csv("KEY,TIME_PERIOD\nX,2026-09-30", "SEK", "2026-09-30") is None
    assert parse_ecb_csv(csv(("2026-09-30", "NaN")), "SEK", "2026-09-30") is None

  def test_never_takes_an_observation_before_the_date(self) -> None:
    assert parse_ecb_csv(csv(("2026-09-29", "11.4")), "SEK", "2026-09-30") is None


@pytest.mark.asyncio
class TestFetchEcbEuroRate:
  async def test_answers_1_for_euro_without_asking_the_ecb(self, fetch: FakeFetch) -> None:
    assert await fetch_ecb_euro_rate("eur", "2026-09-30") == EcbRateLookup(ok=True, rate=rate("1", "2026-09-30", "EUR"))
    assert fetch.urls == []

  async def test_asks_for_the_date_and_the_ten_days_after_it_and_remembers_a_published_rate(self, fetch: FakeFetch) -> None:
    fetch.default = httpx.Response(200, text=csv(("2026-09-30", "11.331")))

    first = await fetch_ecb_euro_rate("SEK", "2026-09-30")
    second = await fetch_ecb_euro_rate("SEK", "2026-09-30")

    assert first == EcbRateLookup(ok=True, rate=rate("11.331", "2026-09-30"))
    assert second == first
    assert len(fetch.urls) == 1
    url = fetch.urls[0]
    assert "/EXR/D.SEK.EUR.SP00.A?" in url
    assert "startPeriod=2026-09-30&endPeriod=2026-10-10" in url
    assert "detail=dataonly&format=csvdata" in url

  async def test_answers_no_rate_when_the_ecb_has_none_yet_and_asks_again_next_time(self, fetch: FakeFetch) -> None:
    fetch.default = httpx.Response(200, text="")

    assert await fetch_ecb_euro_rate("SEK", "2026-12-31") == EcbRateLookup(ok=True, rate=None)
    await fetch_ecb_euro_rate("SEK", "2026-12-31")
    assert len(fetch.urls) == 2

  async def test_reads_404_as_no_rate(self, fetch: FakeFetch) -> None:
    # A currency the ECB does not quote.
    fetch.default = httpx.Response(404, text="No results found.")
    assert await fetch_ecb_euro_rate("XAU", "2026-09-30") == EcbRateLookup(ok=True, rate=None)

  async def test_answers_unavailable_when_the_ecb_fails_or_cannot_be_reached(self, fetch: FakeFetch) -> None:
    fetch.queue.append(httpx.Response(503, text=""))
    assert await fetch_ecb_euro_rate("SEK", "2026-09-30") == EcbRateLookup(ok=False)

    fetch.queue.append(httpx.ConnectError("ECONNRESET"))
    assert await fetch_ecb_euro_rate("SEK", "2026-09-30") == EcbRateLookup(ok=False)

  async def test_never_builds_a_url_from_a_currency_or_date_that_is_not_one(self, fetch: FakeFetch) -> None:
    assert await fetch_ecb_euro_rate("SEK/../x", "2026-09-30") == EcbRateLookup(ok=True, rate=None)
    assert await fetch_ecb_euro_rate("SEK", "30/09/2026") == EcbRateLookup(ok=True, rate=None)
    assert fetch.urls == []
