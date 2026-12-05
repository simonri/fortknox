"""The run ledger: one cron_runs row per run of a scheduled job (port of src/lib/cron/run-ledger.ts).

The cron wrapper opens a row when a run starts and closes it when the job answers or raises. A run killed at its time
limit never reaches the close, and that is the point: the row stays 'running', and the watch job (api.events.cron.watch)
reads it as a killed run and tells the team.

The ledger never gets in the way of the job it records: both writes are best effort, their waits are capped, and a
failure is a warning, never an error of the job. A run whose start could not be written simply has no row; the watch
job then sees a schedule without runs, which is reported too.

Each write runs on a session of its own and commits at once, never in the job's transaction: a run killed mid-way must
leave its 'running' row behind. A write that has not answered in time is left running, not cancelled ("the row may still
land"), as the TS's Promise.race left the request in flight.

Wiring the ledger into the cron wrapper (api.common.cron_context, the port of withCronContext) is platform.delta.02's;
the wrapper must record Accounted's scheduled path (api.events.cron.scheduled_jobs), which is what the watch reads.
"""

import asyncio
import json
import math
import time
import uuid
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import bindparam

from api.common.js_error import database_error_fields, error_message, error_name
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_logger
from api.common.observability.redact import redact, redact_string
from api.settings import Environment, settings

log = create_logger("cron/run-ledger")

type LedgerClient = Callable[[], AbstractAsyncContextManager[AsyncSession]]
"""Opens a session of the ledger's own (the TS's service-role client)."""

LEDGER_START_WAIT_MS = 2_000
"""How long a run waits for its start to be written before it goes on (the row may still land)."""
LEDGER_CLOSE_BUDGET_MS = 4_000
"""How long the close may take in all, its one retry included, when the run has the time."""

MAX_SUMMARY_BYTES = 4_000
"""The summary kept per run: what the job answered, when it is small enough to be worth a column."""
_MAX_ERROR_CHARS = 500
_ROW_EXISTS = "23505"
"""PostgreSQL's unique violation: the row is there already."""

type CronRunOutcome = Literal["ok", "failed"]


@dataclass(frozen=True, slots=True)
class CronRunStart:
  path: str
  """The scheduled path, e.g. /api/payments/orders/status/cron: the key the schedule is known by."""
  operation: str
  """The wrapper's operation name, e.g. cron.payment_order_status."""
  limit_ms: int | None
  """The job's time limit in ms, when the caller passes it."""
  request_id: str


@dataclass(frozen=True, slots=True)
class CronRun:
  """A run the ledger knows about: the id its row has, or will have once the start lands."""

  id: str
  start: CronRunStart


@dataclass(frozen=True, slots=True)
class CronRunFinish:
  status: CronRunOutcome
  http_status: int | None
  duration_ms: float
  summary: Any = None
  """The answer's body; kept when it is JSON and small."""
  error: Any = None


def _reason_text(reason: Any) -> str:
  if isinstance(reason, BaseException):
    fields = database_error_fields(reason)
    return fields["message"] if fields else error_message(reason)
  if isinstance(reason, dict) and "message" in reason:
    return str(reason["message"])
  return str(reason)


def _not_recorded(what: str, where: dict[str, Any], reason: Any) -> None:
  """A ledger write that did not land, as a warning: the job goes on, and a ledger that stays broken shows up as every
  job missed (the watch job)."""
  log.warn(f"cron run {what} could not be recorded", {**where, "reason": redact_string(_reason_text(reason))[:200]})


def _ledger_client() -> LedgerClient | None:
  # The test suite runs cron jobs by the hundred; the ledger's own tests pass a client in.
  if settings.ENV == Environment.testing:
    return None
  from api.worker import AsyncSessionMaker

  return AsyncSessionMaker


_in_flight: set[asyncio.Task[Any]] = set()


async def _within[T](work: Coroutine[Any, Any, T], timeout_ms: float) -> tuple[bool, T | None, BaseException | None]:
  """Run `work` for at most timeout_ms: (answered, result, error). A write still running at the deadline is left to
  finish on its own, never cancelled."""
  task: asyncio.Task[T] = asyncio.ensure_future(work)
  _in_flight.add(task)
  task.add_done_callback(_in_flight.discard)
  done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout_ms) / 1000)
  if not done:
    return False, None, None
  error = task.exception()
  return True, (None if error else task.result()), error


def _sqlstate(error: BaseException | None) -> str | None:
  fields = database_error_fields(error) if error is not None else None
  return fields["code"] if fields else None


def _utf16_length(value: str) -> int:
  return len(value.encode("utf-16-le")) // 2


def storable_summary(summary: Any) -> Any:
  """The summary as stored: redacted like every log line, and None unless it is a JSON value that fits."""
  if summary is None:
    return None
  try:
    serialized = js_stringify(to_js_value(redact(summary)))
  except (TypeError, ValueError, RecursionError):
    # Not a JSON value (a cycle, a set): the run is recorded without a summary.
    return None
  return json.loads(serialized) if serialized and _utf16_length(serialized) <= MAX_SUMMARY_BYTES else None


def storable_error(error: Any) -> str | None:
  """An error text safe to keep: redacted like every log line, and short."""
  if error is None:
    return None
  if isinstance(error, BaseException):
    raw = f"{error_name(error)}: {error_message(error)}"
  elif isinstance(error, str):
    raw = error
  else:
    try:
      raw = js_stringify(to_js_value(error))
    except (TypeError, ValueError):
      raw = str(error)
  return redact_string(raw)[:_MAX_ERROR_CHARS] or None


async def _insert(client: LedgerClient, row: dict[str, Any]) -> None:
  columns = ", ".join(row)
  values = ", ".join(f":{name}" for name in row)
  statement = text(f"INSERT INTO cron_runs ({columns}) VALUES ({values})")
  if "summary" in row:
    statement = statement.bindparams(bindparam("summary", type_=JSONB))
  async with client() as session:
    await session.execute(statement, row)
    await session.commit()


_CLOSE = text(
  """
  UPDATE cron_runs
     SET status = :status, finished_at = :finished_at, duration_ms = :duration_ms, http_status = :http_status,
         summary = :summary, error = :error
   WHERE id = :id AND status IN ('running', 'timed_out')
  RETURNING id
  """
).bindparams(bindparam("summary", type_=JSONB))


async def _close(client: LedgerClient, run_id: str, fields: dict[str, Any]) -> list[Any]:
  async with client() as session:
    rows = (await session.execute(_CLOSE, {**fields, "id": run_id})).all()
    await session.commit()
  return rows


async def start_cron_run(start: CronRunStart, client: LedgerClient | None | Literal["default"] = "default") -> CronRun | None:
  """Open the run's row. Returns the run, or None when the ledger is not available or refused the write: the run goes
  on either way. The id is made here, not by the database, so a start that is slow to land can still be closed by the
  finish."""
  where: dict[str, Any] = {
    "path": start.path,
    "operation": start.operation,
    **({"limitMs": start.limit_ms} if start.limit_ms is not None else {}),
    "requestId": start.request_id,
  }
  try:
    ledger = _ledger_client() if client == "default" else client
    if ledger is None:
      return None
    run_id = str(uuid.uuid4())
    row = {"id": run_id, "path": start.path, "operation": start.operation, "limit_ms": start.limit_ms, "request_id": start.request_id}
    answered, _, error = await _within(_insert(ledger, row), LEDGER_START_WAIT_MS)
    if not answered:
      # No answer yet is not a refusal: the row may still land, and the finish handles both.
      _not_recorded("start", where, "no answer in time")
      return CronRun(id=run_id, start=start)
    if error is not None:
      _not_recorded("start", where, error)
      return None
    return CronRun(id=run_id, start=start)
  except Exception as err:
    _not_recorded("start", where, err)
    return None


async def finish_cron_run(
  run: CronRun | None,
  finish: CronRunFinish,
  client: LedgerClient | None | Literal["default"] = "default",
  wait_ms: float = LEDGER_CLOSE_BUDGET_MS,
) -> None:
  """Close the run's row: while it is still open, or after the watch job called it timed_out. A run that answers was not
  killed, whatever the clock said, so its own answer replaces that verdict.

  When there is no row to close, the start has not landed: the finished row is written under the run's id instead, so a
  start that lands after it fails on the primary key. Without that, the late start would be the only row: open, and read
  by the watch as a run that was killed.

  Waits at most wait_ms in all. A close that does not answer is not tried again (it is in flight and usually lands); one
  the database refused is tried once more while time is left."""
  if run is None:
    return
  where = {"runId": run.id}
  try:
    ledger = _ledger_client() if client == "default" else client
    if ledger is None:
      return
    until = time.monotonic() * 1000 + wait_ms

    def left() -> float:
      return until - time.monotonic() * 1000

    now = datetime.now(UTC)
    duration_ms = max(0, _js_round(finish.duration_ms))
    fields = {
      "status": finish.status,
      "finished_at": now,
      "duration_ms": duration_ms,
      "http_status": finish.http_status,
      "summary": storable_summary(finish.summary),
      "error": storable_error(finish.error),
    }

    answered, closed, error = await _within(_close(ledger, run.id, fields), left())
    if answered and error is not None and left() > 0:
      answered, closed, error = await _within(_close(ledger, run.id, fields), left())
    if not answered:
      return _not_recorded("finish", where, "no answer in time")
    if error is not None:
      return _not_recorded("finish", where, error)
    if closed:
      return None

    # Nothing to close: the start has not landed. Write the finished run.
    row = {
      "id": run.id,
      "path": run.start.path,
      "operation": run.start.operation,
      "limit_ms": run.start.limit_ms,
      "request_id": run.start.request_id,
      "started_at": now - timedelta(milliseconds=duration_ms),
      **fields,
    }
    answered, _, error = await _within(_insert(ledger, row), left())
    if not answered:
      return _not_recorded("finish", where, "no answer in time")
    if error is None:
      return None
    if _sqlstate(error) != _ROW_EXISTS:
      return _not_recorded("finish", where, error)
    # The start landed between the two: it is the open row now, close it.
    answered, _, error = await _within(_close(ledger, run.id, fields), left())
    if not answered:
      return _not_recorded("finish", where, "no answer in time")
    if error is not None:
      _not_recorded("finish", where, error)
  except Exception as err:
    _not_recorded("finish", where, err)
  return None


def _js_round(value: float) -> int:
  """`Math.round`: halves toward +infinity."""
  return math.floor(value + 0.5)


async def drain_in_flight() -> None:
  """Wait for the writes left running past their deadline (tests, and a worker shutting down)."""
  while _in_flight:
    await asyncio.gather(*list(_in_flight), return_exceptions=True)
