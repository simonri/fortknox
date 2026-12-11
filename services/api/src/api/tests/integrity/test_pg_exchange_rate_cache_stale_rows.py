"""Port of tests/pg/exchange-rate-cache-stale-rows.pg.test.ts.

The shared exchange_rates cache heals a row stored before its date was published (crm#1740), against real Postgres:
the writer replaces the row in place (INSERT ... ON CONFLICT DO UPDATE), while a settled weekend or holiday row is
served as stored. Riksbanken is stubbed at api.common.fetch; postgrest-over-pg.ts's service-role writer is the test's
AsyncSession (Fortknox has no client roles, PLAN 4.1 step 4).

api.currency.riksbanken is at the previous pin until its delta row closes (src/lib/currency/riksbanken.ts,
ledger.delta): the settled-row check, the upsert and NZD arrive with it, so both cases are held behind the pin.
"""

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.currency import riksbanken
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  behind_pin("files", "src/lib/currency/riksbanken.ts", "the settled-row cache check and in-place upsert of crm#1740"),
]

# A currency and year no other pg suite seeds, so the rows are this file's own.
CURRENCY = "NZD"


class Riksbanken:
  """Riksbanken's range endpoint, publishing exactly these observations."""

  def __init__(self, observations: list[dict[str, Any]]) -> None:
    self.observations = observations
    self.calls = 0

  async def __call__(self, url: str, init: Any = None) -> httpx.Response:
    if not url.startswith("https://api.riksbank.se/"):
      raise AssertionError(f"unexpected request {url}")
    self.calls += 1
    return httpx.Response(200, content=json.dumps(self.observations).encode())


@pytest.fixture
def stub_riksbanken(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
  def install(observations: list[dict[str, Any]]) -> Riksbanken:
    stub = Riksbanken(observations)
    monkeypatch.setattr(fetch_module, "fetch", stub)
    return stub

  reset = getattr(riksbanken, "reset_exchange_rate_state_for_tests", None)
  if reset is not None:
    reset()
  yield install
  if reset is not None:
    reset()


async def seed_row(session: AsyncSession, rate_date: date, rate: Decimal, observation_date: date, fetched_at: datetime) -> None:
  await session.execute(
    text("""
      INSERT INTO exchange_rates (currency, rate_date, rate, observation_date, source, fetched_at)
      VALUES (:c, :d, :rate, :obs, 'riksbanken', :fetched_at)
    """),
    {"c": CURRENCY, "d": rate_date, "rate": rate, "obs": observation_date, "fetched_at": fetched_at},
  )


async def stored_rows(session: AsyncSession, rate_date: date) -> list[Any]:
  rows = await session.execute(
    text("SELECT rate, observation_date, fetched_at FROM exchange_rates WHERE currency = :c AND rate_date = :d"),
    {"c": CURRENCY, "d": rate_date},
  )
  return list(rows)


class TestARowStoredBeforeItsDateWasPublished:
  async def test_is_looked_up_again_and_replaced_in_place_with_the_dates_own_observation(self, session: AsyncSession, stub_riksbanken: Any) -> None:
    # Thursday's row, stored on Thursday morning with Wednesday's rate.
    await seed_row(session, date(2025, 9, 4), Decimal("9.99"), date(2025, 9, 3), datetime(2025, 9, 4, 3, tzinfo=UTC))
    stub = stub_riksbanken([{"date": "2025-09-03", "value": 9.99}, {"date": "2025-09-04", "value": 10.01}])

    result = await riksbanken.fetch_exchange_rate(CURRENCY, "2025-09-04", session)  # type: ignore[arg-type]

    assert result == {"currency": CURRENCY, "rate": Decimal("10.01"), "date": "2025-09-04"}
    assert stub.calls == 1
    rows = await stored_rows(session, date(2025, 9, 4))
    assert len(rows) == 1
    assert rows[0].rate == Decimal("10.01")
    assert rows[0].observation_date == date(2025, 9, 4)
    assert rows[0].fetched_at > datetime(2025, 9, 5, tzinfo=UTC)

    # From now on the cache answers without Riksbanken.
    reset = getattr(riksbanken, "reset_exchange_rate_state_for_tests", None)
    if reset is not None:
      reset()
    stub.calls = 0
    assert await riksbanken.fetch_exchange_rate(CURRENCY, "2025-09-04", session) == result  # type: ignore[arg-type]
    assert stub.calls == 0

  async def test_serves_a_holiday_row_fetched_after_the_holiday_as_stored_the_previous_banking_days_rate(
    self, session: AsyncSession, stub_riksbanken: Any
  ) -> None:
    await seed_row(session, date(2025, 6, 6), Decimal("10.37"), date(2025, 6, 5), datetime(2025, 6, 9, 5, tzinfo=UTC))
    stub = stub_riksbanken([])

    result = await riksbanken.fetch_exchange_rate(CURRENCY, "2025-06-06", session)  # type: ignore[arg-type]

    assert result == {"currency": CURRENCY, "rate": Decimal("10.37"), "date": "2025-06-05"}
    assert stub.calls == 0
    rows = await stored_rows(session, date(2025, 6, 6))
    assert rows[0].fetched_at == datetime(2025, 6, 9, 5, tzinfo=UTC)
