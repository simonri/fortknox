"""Port of tests/pg/cron-runs.pg.test.ts: the run ledger of the scheduled jobs (migration 20261112183702_cron_runs).

The shape (a row is running exactly while it has no finished_at, six statuses, a positive limit), the conditional
writes the wrapper and the watch job make (a close lands on a running or timed-out row only; the report claim returns
a row once), and the one copy of a failed pg_cron run (uq_cron_runs_pg_cron_failure) run against the kept table. The
two RPCs are python_service, ported by events.api.03 into api.events.cron.repository, and are called there.

failed_pg_cron_runs reads pg_cron's own tables, which the test database does not have (Fortknox schedules its jobs in
the worker). The case stands in a minimal `cron` schema inside the test's transaction (cron.job and
cron.job_run_details with the columns the port reads), writes the TS's scheduler rows into it and calls the port; the
rollback removes it. A database that does run pg_cron skips the case rather than writing into the real scheduler.

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): 'has RLS enabled, no policies, and no privileges for
anon or authenticated' and 'lets a signed-in member neither read the ledger nor call its functions' (cron_runs has no
company and no route reads it; the watch job is a worker actor).
"""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.events.cron import repository
from api.tests.fixtures.pg import refused, scalar, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PATH = "/api/pg-test/cron-runs/cron"


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def returning(session: AsyncSession, sql: str, **params: Any) -> list[Any]:
  async with session.begin_nested():
    return list((await session.execute(text(sql), params)).all())


async def db_now(session: AsyncSession) -> datetime:
  return await scalar(session, "SELECT now()")


class TestCronRuns:
  async def test_opens_a_run_as_running_with_no_finish_and_refuses_a_status_the_ledger_does_not_know_or_a_finish_that_disagrees(
    self, session: AsyncSession
  ) -> None:
    opened = await returning(
      session,
      "INSERT INTO cron_runs (path, operation, limit_ms, request_id) VALUES (:p, 'cron.pg_test', 300000, 'cron_pg') RETURNING status, finished_at, alerted_at",
      p=f"{PATH}/shape",
    )
    assert [tuple(row) for row in opened] == [("running", None, None)]

    for sql, constraint in (
      ("INSERT INTO cron_runs (path, operation, status, finished_at) VALUES (:p, 'x', 'skipped', now())", "cron_runs_status_check"),
      ("INSERT INTO cron_runs (path, operation, status) VALUES (:p, 'x', 'expected')", "cron_runs_running_is_open"),
      ("INSERT INTO cron_runs (path, operation, status) VALUES (:p, 'x', 'ok')", "cron_runs_running_is_open"),
      ("INSERT INTO cron_runs (path, operation, status, finished_at) VALUES (:p, 'x', 'running', now())", "cron_runs_running_is_open"),
      ("INSERT INTO cron_runs (path, operation, limit_ms) VALUES (:p, 'x', 0)", "cron_runs_limit_ms_check"),
    ):
      async with refused(session, constraint):
        await session.execute(text(sql), {"p": PATH})

  async def test_opens_a_row_under_an_id_the_caller_made_and_the_first_sight_row_of_a_scheduled_job_is_a_finished_row_of_its_own_status(
    self, session: AsyncSession
  ) -> None:
    run_id = UUID("6f1c1e0a-2b0f-4d7e-9d0a-3f5a7c9b1e21")
    await run(
      session,
      "INSERT INTO cron_runs (id, path, operation, limit_ms, request_id) VALUES (:id, :p, 'cron.pg_test', 60000, 'cron_pg')",
      id=run_id,
      p=f"{PATH}/own-id",
    )
    rows = (await session.execute(text("SELECT id, status FROM cron_runs WHERE path = :p"), {"p": f"{PATH}/own-id"})).all()
    assert [tuple(row) for row in rows] == [(run_id, "running")]

    expected = await returning(
      session,
      "INSERT INTO cron_runs (path, operation, status, started_at, finished_at) VALUES (:p, 'cron.watch', 'expected', now(), now()) RETURNING status",
      p=f"{PATH}/expected",
    )
    assert [tuple(row) for row in expected] == [("expected",)]

  async def test_closes_a_run_that_is_running_or_was_called_timed_out_and_nothing_else(self, session: AsyncSession) -> None:
    path = f"{PATH}/close"
    late, live, closed = (
      row.id
      for row in await returning(
        session,
        """
        INSERT INTO cron_runs (path, operation, status, started_at, finished_at) VALUES
          (:p, 'x', 'running', now() - interval '10 minutes', NULL),
          (:p, 'x', 'running', now(), NULL),
          (:p, 'x', 'failed', now() - interval '1 hour', now() - interval '1 hour')
        RETURNING id
        """,
        p=path,
      )
    )

    # The watch job: still open past its limit. Only while running.
    called = await returning(
      session,
      "UPDATE cron_runs SET status = 'timed_out', finished_at = now() WHERE id = ANY(CAST(:ids AS uuid[])) AND status = 'running' RETURNING id",
      ids=[late, closed],
    )
    assert [row.id for row in called] == [late]

    # The wrapper's close, as it writes it, for all three.
    close = """
      UPDATE cron_runs SET status = 'ok', finished_at = now(), duration_ms = 1200, http_status = 200
       WHERE id = :id AND status IN ('running', 'timed_out') RETURNING id
    """
    assert [row.id for row in await returning(session, close, id=late)] == [late]
    assert [row.id for row in await returning(session, close, id=live)] == [live]
    assert await returning(session, close, id=closed) == []

    after = (await session.execute(text("SELECT id, status FROM cron_runs WHERE path = :p"), {"p": path})).all()
    assert {row.id: row.status for row in after} == {late: "ok", live: "ok", closed: "failed"}

  async def test_takes_a_failed_run_of_the_database_scheduler_once(self, session: AsyncSession) -> None:
    copy = text("""
      INSERT INTO cron_runs (path, operation, status, started_at, finished_at, error)
      VALUES ('pg_cron:pg-test-job', 'pg_cron', 'failed', '2026-11-01T06:00:00Z', '2026-11-01T06:00:00Z', 'x')
    """)
    await step(session, copy)
    async with refused(session, "uq_cron_runs_pg_cron_failure"):
      await session.execute(copy)
    # A job's own runs may share a path and a start time: the key is for the scheduler's rows only.
    twin = (
      "INSERT INTO cron_runs (path, operation, status, started_at, finished_at) VALUES (:p, 'cron.x', 'ok', '2026-11-01T06:00:00Z', '2026-11-01T06:00:01Z')"
    )
    await run(session, twin, p=f"{PATH}/twin")
    await run(session, twin, p=f"{PATH}/twin")

  async def test_claims_a_problem_for_a_report_once_and_again_after_the_claim_is_released(self, session: AsyncSession) -> None:
    [(run_id,)] = await returning(
      session,
      "INSERT INTO cron_runs (path, operation, status, finished_at, http_status) VALUES (:p, 'x', 'failed', now(), 500) RETURNING id",
      p=f"{PATH}/claim",
    )
    claim = "UPDATE cron_runs SET alerted_at = now() WHERE id = ANY(CAST(:ids AS uuid[])) AND alerted_at IS NULL RETURNING id"

    assert [row.id for row in await returning(session, claim, ids=[run_id])] == [run_id]
    # An overlapping watch run sees the same problem: nothing comes back, nothing is mailed twice.
    assert await returning(session, claim, ids=[run_id]) == []
    # A digest that could not be sent releases the claim.
    await run(session, "UPDATE cron_runs SET alerted_at = NULL WHERE id = :id", id=run_id)
    assert [row.id for row in await returning(session, claim, ids=[run_id])] == [run_id]


class TestCronLatestRuns:
  async def test_answers_the_newest_start_of_each_given_path_and_leaves_out_a_path_with_no_row(self, session: AsyncSession) -> None:
    a = f"{PATH}/latest-a"
    b = f"{PATH}/latest-b"
    never = f"{PATH}/latest-never-ran"
    await run(
      session,
      """
      INSERT INTO cron_runs (path, operation, status, started_at, finished_at) VALUES
        (:a, 'x', 'ok', '2001-01-01T00:00:00Z', '2001-01-01T00:00:01Z'),
        (:a, 'x', 'ok', now() - interval '2 hours', now()),
        (:a, 'x', 'missed', now() - interval '5 minutes', now()),
        (:b, 'x', 'failed', now() - interval '1 day', now()),
        (:c, 'x', 'ok', now(), now())
      """,
      a=a,
      b=b,
      c=f"{PATH}/latest-not-asked-for",
    )

    now = await db_now(session)
    latest = await repository.cron_latest_runs(session, [a, b, never])
    ages = sorted((path, round((now - started).total_seconds() / 60)) for path, started in latest)
    assert ages == [(a, 5), (b, 1440)]


class TestFailedPgCronRuns:
  async def test_answers_the_failed_runs_of_the_database_scheduler_since_a_moment_per_job_with_the_newest_message(self, session: AsyncSession) -> None:
    if await scalar(session, "SELECT to_regclass('cron.job') IS NOT NULL OR to_regclass('cron.job_run_details') IS NOT NULL"):
      pytest.skip("this database runs pg_cron: the stand-in scheduler tables would shadow the real ones")
    # The scheduler's own bookkeeping, as pg_cron keeps it: a job with two failed runs, one succeeded and one still
    # running. The stand-in tables live in this test's transaction only.
    await session.execute(text("CREATE SCHEMA cron"))
    await session.execute(text("CREATE TABLE cron.job (jobid bigint PRIMARY KEY, jobname text)"))
    await session.execute(
      text("""
        CREATE TABLE cron.job_run_details (
          jobid bigint, runid bigint PRIMARY KEY, database text, username text, command text, status text,
          return_message text, start_time timestamptz, end_time timestamptz
        )
      """)
    )
    jobname = "pg-test-cron-runs-failing"
    await session.execute(text("INSERT INTO cron.job (jobid, jobname) VALUES (41, :n)"), {"n": jobname})
    await session.execute(
      text("""
        INSERT INTO cron.job_run_details (jobid, runid, database, username, command, status, return_message, start_time, end_time) VALUES
          (41, 1, current_database(), current_user, 'SELECT 1', 'failed', 'ERROR: older', now() - interval '3 hours', now() - interval '3 hours'),
          (41, 2, current_database(), current_user, 'SELECT 1', 'failed', 'ERROR: writes to an archived company are refused',
           now() - interval '1 hour', now() - interval '1 hour'),
          (41, 3, current_database(), current_user, 'SELECT 1', 'succeeded', '1 row', now() - interval '30 minutes', now() - interval '30 minutes'),
          (41, 4, current_database(), current_user, 'SELECT 1', 'running', NULL, now(), NULL),
          (41, 5, current_database(), current_user, 'SELECT 1', 'failed', 'ERROR: last week', now() - interval '8 days', now() - interval '8 days')
      """)
    )
    now = await db_now(session)
    failures = [f for f in await repository.failed_pg_cron_runs(session, now - timedelta(days=1)) if f.jobname == jobname]
    assert [(f.jobname, f.failed_runs, f.last_message) for f in failures] == [(jobname, 2, "ERROR: writes to an archived company are refused")]
    assert [f for f in await repository.failed_pg_cron_runs(session, now - timedelta(minutes=10)) if f.jobname == jobname] == []
