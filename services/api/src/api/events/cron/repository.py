"""The cron_runs reads and writes of the cron watch, and the two RPCs it called, ported from SQL (db_objects
python_service): cron_latest_runs and failed_pg_cron_runs.

Every function runs its statement in a savepoint and commits it, as each PostgREST call of the TS committed on its own:
a step that fails leaves the steps before it written, and a claim is visible to an overlapping watch before its mail.
cron_runs has no company: these are raw SQL, as the service role read the table.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class ProblemRow:
  id: str
  path: str
  operation: str
  status: str
  started_at: datetime
  duration_ms: int | None
  limit_ms: int | None
  http_status: int | None
  error: str | None


@dataclass(frozen=True, slots=True)
class PgCronFailure:
  jobname: str
  failed_runs: int
  last_failed_at: datetime
  last_message: str | None


async def _run(session: AsyncSession, statement: TextClause, params: dict[str, Any] | None = None) -> Any:
  async with session.begin_nested():
    result = await session.execute(statement, params or {})
    rows = result.all() if result.returns_rows else None
    count = result.rowcount  # type: ignore[attr-defined]
  await session.commit()
  return rows if rows is not None else count


async def probe(session: AsyncSession) -> None:
  await _run(session, text("SELECT id FROM cron_runs LIMIT 1"))


async def open_runs_started_before(session: AsyncSession, before: datetime, limit: int) -> list[Any]:
  return await _run(
    session,
    text("SELECT id::text AS id, started_at, limit_ms FROM cron_runs WHERE status = 'running' AND started_at < :before ORDER BY started_at ASC LIMIT :limit"),
    {"before": before, "limit": limit},
  )


async def close_killed(session: AsyncSession, ids: Sequence[str], at: datetime, error: str) -> int:
  # Only while still open: a run that finished meanwhile keeps its own answer.
  rows = await _run(
    session,
    text(
      "UPDATE cron_runs SET status = 'timed_out', finished_at = :at, error = :error "  # noqa: ISC002
      "WHERE id = ANY(CAST(:ids AS uuid[])) AND status = 'running' RETURNING id"
    ),
    {"ids": list(ids), "at": at, "error": error},
  )
  return len(rows)


async def cron_latest_runs(session: AsyncSession, paths: Sequence[str]) -> list[tuple[str, datetime]]:
  """The cron_latest_runs(p_paths) RPC: each path's newest started_at, for the paths that have a row."""
  rows = await _run(
    session,
    text(
      """
      SELECT p.path, newest.started_at AS last_started_at
        FROM unnest(CAST(:paths AS text[])) AS p(path)
        CROSS JOIN LATERAL (
          SELECT r.started_at FROM cron_runs r WHERE r.path = p.path ORDER BY r.started_at DESC LIMIT 1
        ) AS newest
      """
    ),
    {"paths": list(paths)},
  )
  return [(row.path, row.last_started_at) for row in rows]


async def insert_watch_row(
  session: AsyncSession, *, path: str, operation: str, status: str, started_at: datetime, limit_ms: int | None = None, error: str | None = None
) -> None:
  await _run(
    session,
    text(
      "INSERT INTO cron_runs (path, operation, status, started_at, finished_at, limit_ms, error) "  # noqa: ISC002
      "VALUES (:path, :operation, :status, :started_at, :started_at, :limit_ms, :error)"
    ),
    {"path": path, "operation": operation, "status": status, "started_at": started_at, "limit_ms": limit_ms, "error": error},
  )


_FAILED_PG_CRON_RUNS = text(
  """
  SELECT coalesce(j.jobname, 'job ' || j.jobid::text)::text AS jobname,
         count(*)::bigint AS failed_runs,
         max(d.start_time) AS last_failed_at,
         (array_agg(left(d.return_message, 500) ORDER BY d.start_time DESC))[1]::text AS last_message
    FROM cron.job_run_details d
    JOIN cron.job j ON j.jobid = d.jobid
   WHERE d.start_time >= :since
     AND d.status = 'failed'
   GROUP BY 1
   ORDER BY 1
  """
)


async def failed_pg_cron_runs(session: AsyncSession, since: datetime) -> list[PgCronFailure]:
  """The failed_pg_cron_runs(p_since) RPC: per job of the database's own scheduler, its failed runs since p_since, the
  newest failure and its message. Nothing where pg_cron is not installed (Fortknox schedules its jobs in the worker;
  a database that also runs pg_cron is still read)."""
  [(present,)] = await _run(session, text("SELECT to_regclass('cron.job_run_details') IS NOT NULL AND to_regclass('cron.job') IS NOT NULL"))
  if not present:
    return []
  rows = await _run(session, _FAILED_PG_CRON_RUNS, {"since": since})
  return [PgCronFailure(row.jobname, int(row.failed_runs), row.last_failed_at, row.last_message) for row in rows]


async def has_row_since(session: AsyncSession, path: str, since: datetime) -> bool:
  rows = await _run(session, text("SELECT id FROM cron_runs WHERE path = :path AND started_at >= :since LIMIT 1"), {"path": path, "since": since})
  return len(rows) > 0


async def unreported_problems(session: AsyncSession, since: datetime, limit: int) -> list[ProblemRow]:
  rows = await _run(
    session,
    text(
      """
      SELECT id::text AS id, path, operation, status, started_at, duration_ms, limit_ms, http_status, error
        FROM cron_runs
       WHERE status IN ('failed', 'timed_out', 'missed') AND alerted_at IS NULL AND started_at >= :since
       ORDER BY started_at ASC
       LIMIT :limit
      """
    ),
    {"since": since, "limit": limit},
  )
  return [ProblemRow(**row._mapping) for row in rows]


async def last_reported_at(session: AsyncSession, path: str, status: str) -> datetime | None:
  rows = await _run(
    session,
    text("SELECT alerted_at FROM cron_runs WHERE path = :path AND status = :status AND alerted_at IS NOT NULL ORDER BY alerted_at DESC LIMIT 1"),
    {"path": path, "status": status},
  )
  return rows[0].alerted_at if rows else None


async def stamp_unclaimed(session: AsyncSession, ids: Sequence[str], at: datetime) -> list[str]:
  rows = await _run(
    session,
    text("UPDATE cron_runs SET alerted_at = :at WHERE id = ANY(CAST(:ids AS uuid[])) AND alerted_at IS NULL RETURNING id::text AS id"),
    {"ids": list(ids), "at": at},
  )
  return [row.id for row in rows]


async def release_claims(session: AsyncSession, ids: Sequence[str]) -> None:
  await _run(session, text("UPDATE cron_runs SET alerted_at = NULL WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": list(ids)})


async def prune_before(session: AsyncSession, before: datetime) -> int:
  return int(await _run(session, text("DELETE FROM cron_runs WHERE started_at < :before"), {"before": before}))
