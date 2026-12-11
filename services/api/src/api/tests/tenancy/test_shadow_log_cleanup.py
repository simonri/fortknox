"""Port of src/app/api/permissions/shadow-log/cleanup/cron/__tests__/route.test.ts (3): the permission shadow log's
7-day sweep, now the `permissions.shadow_log_cleanup` actor (api.companies.jobs).

The route's cron secret has no counterpart: the job is a Dramatiq actor on the scheduler, not an HTTP route, so the
first case checks that nothing serves the old path and that the actor is scheduled at 02:15 UTC. The delete runs on
real rows; a failed delete raises, so the worker records the failed run (the route's 5xx).
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.companies import jobs
from api.worker import scheduler_middleware
from api.worker.cron_placeholders import crontab_trigger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class _SessionContext:
  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  async def __aenter__(self) -> AsyncSession:
    return self.session

  async def __aexit__(self, *args: Any) -> None:
    return None


@pytest.fixture
def cron_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncSession:
  async def commit() -> None:
    return None

  monkeypatch.setattr(jobs, "AsyncSessionMaker", lambda: _SessionContext(session))
  monkeypatch.setattr(session, "commit", commit)
  return session


_INSERT_LOG_ROW = """
  INSERT INTO permission_shadow_log
    (id, company_id, user_id, principal_kind, door, today_outcome, decide_outcome, decide_reason, permission, expected, created_at)
  VALUES (:id, :c, :u, 'person', 'route:x', 'allow', 'deny', 'r', 'p', false, :at)
"""


async def _log_row(session: AsyncSession, age: timedelta) -> UUID:
  row_id = uuid4()
  await session.execute(
    text(_INSERT_LOG_ROW),
    {"id": row_id, "c": uuid4(), "u": uuid4(), "at": datetime.now(UTC) - age},
  )
  return row_id


class TestShadowLogCleanup:
  async def test_is_a_scheduled_actor_not_a_route(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/permissions/shadow-log/cleanup/cron")).status_code == 404
    triggers = [t for f, t in scheduler_middleware.cron_triggers if f.__self__.actor_name == "permissions.shadow_log_cleanup"]
    assert len(triggers) == 1
    assert str(triggers[0]) == str(crontab_trigger("15 2 * * *"))

  async def test_deletes_the_rows_older_than_seven_days(self, cron_session: AsyncSession) -> None:
    old = await _log_row(cron_session, timedelta(days=7, minutes=1))
    older = await _log_row(cron_session, timedelta(days=30))
    kept = await _log_row(cron_session, timedelta(days=6, hours=23))
    summary = await jobs.cleanup_permission_shadow_log()
    assert summary.deleted == 2
    days = (datetime.now(UTC) - summary.cutoff).total_seconds() / 86_400
    assert round(days) == 7
    left = (await cron_session.execute(text("SELECT id FROM permission_shadow_log WHERE id IN (:a, :b, :c)"), {"a": old, "b": older, "c": kept})).scalars()
    assert list(left) == [kept]

  async def test_fails_the_run_when_the_delete_fails(self, cron_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_args: Any) -> int:
      raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "delete_shadow_log_before", failing)
    with pytest.raises(RuntimeError, match="boom"):
      await jobs.cleanup_permission_shadow_log()
