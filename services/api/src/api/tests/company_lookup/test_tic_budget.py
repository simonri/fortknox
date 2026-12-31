"""The Lens call budget and its shared cache (port of src/lib/tic-budget/__tests__/budget.test.ts and cache.test.ts), over the real tables.
The counters themselves are integrity/test_pg_external_call_budget.py's."""

from datetime import UTC, date, datetime
from typing import Any

import pytest
from api.common import logger
from api.company_lookup.tic_budget import budget
from api.company_lookup.tic_budget.budget import (
  TIC_CALL_PURPOSES,
  TicReservation,
  reserve_tic_call,
  tic_budget_caps,
  tic_cycle_start,
  to_tic_call_purpose,
)
from api.company_lookup.tic_budget.cache import TicCacheHit, read_tic_response_cache, tic_cache_key, write_tic_response_cache
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.company_lookup.tic_harness import sessions_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

# 2026-10-28 12:00 Stockholm.
NOW = datetime(2026, 10, 28, 11, tzinfo=UTC)
ENDPOINT = "/search-public/companies?q=5560000001&query_by=registrationNumber"
FAILED_OPEN = TicReservation(ok=True, failed_open=True)


@pytest.fixture(autouse=True)
def default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
  for name in type(settings).model_fields:
    if name.startswith(("TIC_BUDGET_", "TIC_MONTHLY_", "TIC_MCP_", "TIC_CACHE_")):
      monkeypatch.setattr(settings, name, "")


class TestTicCycleStart:
  @pytest.mark.parametrize(
    ("now", "start"),
    [
      (datetime(2026, 10, 22, 8, tzinfo=UTC), "2026-10-22"),
      (NOW, "2026-10-22"),
      (datetime(2026, 10, 21, 12, tzinfo=UTC), "2026-09-22"),
      (datetime(2027, 1, 5, 12, tzinfo=UTC), "2026-12-22"),
      # Already the 22nd in Stockholm (UTC+2 until 10-25).
      (datetime(2026, 10, 21, 23, 30, tzinfo=UTC), "2026-10-22"),
    ],
  )
  def test_is_the_last_reset_day_in_stockholm(self, now: datetime, start: str) -> None:
    assert tic_cycle_start(now, 22) == start


class TestTicBudgetCaps:
  def test_the_defaults_leave_the_onboarding_reserve_free(self) -> None:
    caps = tic_budget_caps()
    assert (caps.total, caps.onboarding_reserve, caps.mcp_lookup_per_key_daily, caps.cycle_reset_day) == (3000, 500, 20, 22)
    assert caps.purpose == {"onboarding_lookup": None, "composer": 1200, "refresh": 600, "mcp_lookup": 300, "profile": 200, "other": 200}
    assert sum(cap or 0 for cap in caps.purpose.values()) <= caps.total - caps.onboarding_reserve

  def test_reads_overrides_and_ignores_garbage(self, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
      "TIC_MONTHLY_CALL_BUDGET": "5000",
      "TIC_BUDGET_CAP_MCP_LOOKUP": "50.9",
      "TIC_BUDGET_CAP_PROFILE": "-1",
      "TIC_MCP_LOOKUP_DAILY_PER_KEY": "many",
      "TIC_BUDGET_CYCLE_DAY": "31",
    }.items():
      monkeypatch.setattr(settings, name, value)
    caps = tic_budget_caps()
    assert (caps.total, caps.purpose["mcp_lookup"], caps.purpose["profile"]) == (5000, 50, 200)
    assert (caps.mcp_lookup_per_key_daily, caps.cycle_reset_day) == (20, 28)

  def test_the_reserve_is_never_more_than_the_total(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TIC_MONTHLY_CALL_BUDGET", "100")
    assert tic_budget_caps().onboarding_reserve == 100


class TestToTicCallPurpose:
  def test_keeps_a_known_purpose_and_maps_the_rest_to_other(self) -> None:
    assert [to_tic_call_purpose(p) for p in TIC_CALL_PURPOSES] == list(TIC_CALL_PURPOSES)
    assert [to_tic_call_purpose(p) for p in ("scrape", None, 42, [])] == ["other"] * 4


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(logger, "_should_log", lambda _level: True)


@pytest.mark.asyncio
class TestReserveTicCall:
  @pytest.fixture
  def rpc(self, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    spy = AsyncSpy({"ok": True, "total_calls": 12})
    monkeypatch.setattr(budget, "reserve_external_call", spy)
    return spy

  @pytest.mark.parametrize(
    ("charge", "asked"),
    [
      ({"purpose": "composer"}, ("composer", 1200, 2500, None, None)),
      # The reserve is onboarding's own.
      ({"purpose": "onboarding_lookup"}, ("onboarding_lookup", None, 3000, None, None)),
      ({}, ("other", 200, 2500, None, None)),
      ({"purpose": "mcp_lookup", "subject": "key-1"}, ("mcp_lookup", 300, 2500, "key-1", 20)),
      ({"purpose": "mcp_lookup"}, ("mcp_lookup", 300, 2500, None, None)),
      ({"purpose": "composer", "subject": "key-1"}, ("composer", 1200, 2500, None, None)),
    ],
  )
  async def test_what_is_reserved(self, rpc: AsyncSpy, session: AsyncSession, charge: dict[str, str], asked: tuple[Any, ...]) -> None:
    assert await reserve_tic_call(**charge, sessions=sessions_of(session), now=NOW) == TicReservation(ok=True)  # type: ignore[arg-type]
    assert rpc.calls == [((session, "tic", date(2026, 10, 22), *asked), {})]

  @pytest.mark.parametrize(
    ("setting", "cap", "scope"),
    [("TIC_MCP_LOOKUP_DAILY_PER_KEY", "1", "subject"), ("TIC_BUDGET_CAP_MCP_LOOKUP", "1", "purpose"), ("TIC_MONTHLY_CALL_BUDGET", "501", "total")],
  )
  async def test_denies_with_the_scope_of_the_cap_that_is_spent(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, setting: str, cap: str, scope: str
  ) -> None:
    monkeypatch.setattr(settings, setting, cap)

    async def reserve() -> TicReservation:
      return await reserve_tic_call(purpose="mcp_lookup", subject="k", sessions=sessions_of(session), now=NOW)

    assert await reserve() == TicReservation(ok=True)
    assert await reserve() == TicReservation(ok=False, scope=scope)  # type: ignore[arg-type]

  async def test_a_reservation_survives_the_callers_rollback(self, session: AsyncSession) -> None:
    await reserve_tic_call(purpose="refresh", sessions=sessions_of(session), now=NOW)
    await session.rollback()
    rows = await session.execute(text("SELECT purpose, cycle_start, calls FROM external_call_budget WHERE provider = 'tic'"))
    assert {tuple(row) for row in rows} == {("_total", date(2026, 10, 22), 1), ("refresh", date(2026, 10, 22), 1)}

  @pytest.mark.usefixtures("warnings")
  async def test_fails_open_with_a_warning_when_the_table_is_missing(self, session: AsyncSession) -> None:
    await session.execute(text("ALTER TABLE external_call_budget RENAME TO gone"))
    with capture_logs() as logs:
      assert await reserve_tic_call(purpose="composer", sessions=sessions_of(session), now=NOW) == FAILED_OPEN
    assert "tic budget rpc missing, call allowed (fail open)" in repr(logs)
    assert "42P01" in repr(logs)

  async def test_fails_open_when_the_reservation_raises_or_there_is_no_database(self, rpc: AsyncSpy, session: AsyncSession) -> None:
    rpc.answer = RuntimeError("connection refused")
    assert await reserve_tic_call(purpose="composer", sessions=sessions_of(session), now=NOW) == FAILED_OPEN
    assert await reserve_tic_call(purpose="composer", now=NOW) == FAILED_OPEN


class TestTicCacheKey:
  def test_is_a_hash_so_no_org_number_sits_in_the_key(self) -> None:
    key = tic_cache_key(ENDPOINT)
    assert len(key) == 64
    assert "5560000001" not in key
    assert key == tic_cache_key(ENDPOINT) != tic_cache_key("/companies/1/status")


@pytest.mark.asyncio
class TestTheSharedCache:
  async def test_an_answer_is_shared_for_24_hours(self, session: AsyncSession) -> None:
    sessions = sessions_of(session)
    await write_tic_response_cache(ENDPOINT, {"found": 1}, sessions, NOW)
    row = (await session.execute(text("SELECT provider, cache_key, response, fetched_at, expires_at FROM external_call_cache"))).one()
    assert tuple(row) == ("tic", tic_cache_key(ENDPOINT), {"found": 1}, NOW, NOW.replace(day=29))
    assert await read_tic_response_cache(ENDPOINT, sessions, NOW.replace(hour=23)) == TicCacheHit({"found": 1})
    assert await read_tic_response_cache(ENDPOINT, sessions, NOW.replace(day=29)) is None
    assert await read_tic_response_cache("/companies/1/status", sessions, NOW) is None

  async def test_another_providers_answer_is_not_ours(self, session: AsyncSession) -> None:
    await session.execute(
      text("INSERT INTO external_call_cache (provider, cache_key, response, expires_at) VALUES ('other', :k, '{}', :e)"),
      {"k": tic_cache_key(ENDPOINT), "e": NOW.replace(day=30)},
    )
    assert await read_tic_response_cache(ENDPOINT, sessions_of(session), NOW) is None

  async def test_a_write_replaces_the_answer_and_purges_what_expired(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = sessions_of(session)
    monkeypatch.setattr(settings, "TIC_CACHE_TTL_HOURS", "1")
    await write_tic_response_cache("/old", [1], sessions, NOW)
    await write_tic_response_cache(ENDPOINT, [1], sessions, NOW)
    await write_tic_response_cache(ENDPOINT, [2], sessions, NOW.replace(hour=13))
    rows = await session.execute(text("SELECT response, expires_at FROM external_call_cache"))
    assert [tuple(row) for row in rows] == [([2], NOW.replace(hour=14))]

  async def test_a_null_answer_is_never_written(self, session: AsyncSession) -> None:
    await write_tic_response_cache(ENDPOINT, None, sessions_of(session), NOW)
    assert await session.scalar(text("SELECT count(*) FROM external_call_cache")) == 0

  async def test_a_failed_read_and_no_database_are_misses(self, session: AsyncSession) -> None:
    assert await read_tic_response_cache(ENDPOINT, None, NOW) is None
    await session.execute(text("ALTER TABLE external_call_cache RENAME TO gone"))
    assert await read_tic_response_cache(ENDPOINT, sessions_of(session), NOW) is None

  @pytest.mark.usefixtures("warnings")
  async def test_a_failed_write_only_warns(self, session: AsyncSession) -> None:
    await session.execute(text("ALTER TABLE external_call_cache RENAME TO gone"))
    with capture_logs() as logs:
      await write_tic_response_cache(ENDPOINT, {"found": 1}, sessions_of(session), NOW)
    assert "tic cache write failed" in repr(logs)
