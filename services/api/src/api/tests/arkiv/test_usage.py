"""Port of src/lib/arkiv/__tests__/usage.test.ts, against the real meter table (arkiv_usage_add is a Python statement here, so the
accumulation of tests/pg/arkiv-usage.pg.test.ts is checked through it)."""

import math
from datetime import UTC, datetime
from typing import Any

import pytest
from api.arkiv import usage
from api.arkiv.usage import record_arkiv_usage, sum_usage, usage_since
from api.common.dates import today_iso_stockholm
from api.tests.arkiv.conftest import break_table
from api.tests.documents.conftest import rows
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

SEASONS = pytest.mark.parametrize(
  ("instant", "today", "since_365"),
  [
    pytest.param("2026-07-01T23:30:00Z", "2026-07-02", "2025-07-03", id="summer"),
    pytest.param("2026-01-15T23:30:00Z", "2026-01-16", "2025-01-17", id="winter"),
  ],
)


async def counted(session: AsyncSession, tenant: Seeded) -> list[dict[str, Any]]:
  return await rows(session, "SELECT day::text, activity, units FROM arkiv_usage_daily WHERE company_id = :c ORDER BY activity", c=tenant.company_id)


@pytest.mark.asyncio
class TestRecordArkivUsage:
  async def test_adds_rounded_accumulates_and_skips_nothing_to_count(self, session: AsyncSession, tenant: Seeded) -> None:
    day = today_iso_stockholm()
    await record_arkiv_usage(session, tenant.company_id, "pages_read", 7.4)
    await record_arkiv_usage(session, tenant.company_id, "asks", 0)
    await record_arkiv_usage(session, tenant.company_id, "asks", math.nan)
    assert await counted(session, tenant) == [{"day": day, "activity": "pages_read", "units": 7}]
    await record_arkiv_usage(session, tenant.company_id, "pages_read", 2.5)
    await record_arkiv_usage(session, tenant.company_id, "documents")
    assert [(r["activity"], r["units"]) for r in await counted(session, tenant)] == [("documents", 1), ("pages_read", 10)]

  @SEASONS
  async def test_the_day_key_is_the_swedish_calendar_day(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, instant: str, today: str, since_365: str
  ) -> None:
    monkeypatch.setattr(usage, "today_iso_stockholm", lambda: today_iso_stockholm(datetime.fromisoformat(instant)))
    await record_arkiv_usage(session, tenant.company_id, "pages_vision", 2)
    assert await counted(session, tenant) == [{"day": today, "activity": "pages_vision", "units": 2}]

  async def test_never_raises_a_failed_add_is_a_warning_not_a_stopped_pipeline(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await record_arkiv_usage(session, tenant.company_id, "coffee")  # type: ignore[arg-type]
    await break_table(session, "arkiv_usage_daily")
    await record_arkiv_usage(session, tenant.company_id, "documents")
    # The transaction the pipeline runs in is still usable.
    assert await rows(session, "SELECT 1 AS alive") == [{"alive": 1}]

    async def unreachable(*_args: Any) -> None:
      raise RuntimeError("network")

    monkeypatch.setattr(usage.repository, "add_usage", unreachable)
    await record_arkiv_usage(session, tenant.company_id, "documents")


class TestUsageSinceAndSumUsage:
  def test_counts_a_rolling_window_from_today_inclusive(self) -> None:
    assert usage_since(365, datetime(2026, 9, 17, 10, tzinfo=UTC)) == "2025-09-18"
    assert usage_since(1, datetime(2026, 9, 17, 21, 59, tzinfo=UTC)) == "2026-09-17"

  @SEASONS
  def test_the_window_ends_on_the_swedish_day(self, instant: str, today: str, since_365: str) -> None:
    now = datetime.fromisoformat(instant)
    assert (usage_since(1, now), usage_since(365, now)) == (today, since_365)

  def test_folds_the_rows_per_activity_and_ignores_what_it_does_not_know(self) -> None:
    found = [{"activity": "pages_vision", "units": 3}, {"activity": "pages_vision", "units": "4"}, {"activity": "other", "units": 5}]
    counts = {"documents": 0, "pages_read": 0, "pages_vision": 7, "extractions": 0, "asks": 0}
    assert sum_usage(found, "2025-09-18", 365) == {"since": "2025-09-18", "days": 365, **counts}
