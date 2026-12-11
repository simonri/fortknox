"""Run context for cron actors; port of src/lib/api/with-cron-context.ts.

Accounted's crons were HTTP routes guarded by CRON_SECRET. Fortknox's are Dramatiq actors fired by APScheduler
(PLAN 4.5): there is no request to authenticate, so the secret check is gone, and a failed run raises (the worker
records and retries it) instead of answering 500. What stays:

- a parent request id (`cron_<uuid>`) bound to every log line of one run, so a run's per-item lines can be grepped
  together;
- the run's trace scope (api.common.observability.trace_context): a run has no request and so no `traceparent`, so
  every run opens a new trace, bound to the logger;
- the extension gate (`require_extension`): a cron that runs an integration this installation does not run is
  skipped before its body, a skip and not an outage, and returns {skipped, reason, processed} as Accounted answered;
- the commit-actor scope: the body runs as a 'cron' actor labelled with the operation, so every verifikat the job
  commits through the engine records which job posted it;
- the run ledger (cron_runs, api.events.run_ledger): a row when the run starts, closed as ok or failed when the body
  returns or raises, then the error tracker drained, each within what the job's time limit leaves;
- `for_each`, which runs the iteratee per item in an isolated try/except with a child id (`cron_item_<uuid>`) and
  logs the outcome. A single failing item never aborts the run; the summary counts it.

Usage:

  @actor(actor_name="invoices.reminders", cron_trigger=...)
  @with_cron_context("cron.invoice-reminders")
  async def invoice_reminders(ctx: CronContext) -> CronForEachResult:
    reminders = await load_due_reminders()
    return await ctx.for_each("reminder", reminders, send_reminder)
"""

import functools
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

import structlog

from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.js_json import js_stringify
from api.common.observability.sink import flush_observability
from api.common.observability.trace_context import new_trace_id, run_with_trace
from api.events.run_ledger import LEDGER_CLOSE_BUDGET_MS, MAX_SUMMARY_BYTES, CronRun, finish_cron_run, start_cron_run
from api.events.schedule import scheduled_job_for
from api.integrations.registry import extension_registry
from api.logging import Logger

__all__ = [
  "CronContext",
  "CronFailure",
  "CronForEachResult",
  "CronItemContext",
  "cron_commit_actor",
  "finish_cron_run",
  "flush_observability",
  "generate_request_id",
  "scheduled_job_for",
  "start_cron_run",
  "with_cron_context",
]


class CronFailure(TypedDict):
  index: int
  error: str


@dataclass(slots=True)
class CronForEachResult:
  total: int
  succeeded: int = 0
  failed: int = 0
  failures: list[CronFailure] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CronItemContext:
  """Per-item context: `request_id` is a child of the run's parent request id."""

  request_id: str
  log: Logger
  parent_request_id: str


def generate_request_id(prefix: Literal["cron", "cron_item"] = "cron") -> str:
  return f"{prefix}_{uuid.uuid4()}"


def _error_message(error: BaseException) -> str:
  # `err instanceof Error ? err.message : String(err)`; a Python exception's message is its str().
  return str(error)


@dataclass(frozen=True, slots=True)
class CronContext:
  request_id: str
  log: Logger
  # Epoch ms when the run started, before the extension gate: an absolute run budget measured from here also covers
  # the extension initialization the gate may trigger.
  started_at: int = 0

  async def for_each[T](self, label: str, items: Sequence[T], iteratee: Callable[[T, CronItemContext], Awaitable[None]]) -> CronForEachResult:
    """Iterate items with an isolated try/except and structured per-item logs. The summary is suitable to log or
    return so an operator sees how many succeeded and failed at a glance."""
    result = CronForEachResult(total=len(items))
    for i, item in enumerate(items):
      item_request_id = generate_request_id("cron_item")
      item_log = self.log.bind(itemRequestId=item_request_id, itemIndex=i, itemLabel=label)
      item_ctx = CronItemContext(request_id=item_request_id, log=item_log, parent_request_id=self.request_id)
      try:
        await iteratee(item, item_ctx)
      except Exception as error:
        result.failed += 1
        result.failures.append({"index": i, "error": _error_message(error)})
        item_log.error("cron item failed", exc_info=error)
      else:
        result.succeeded += 1
        item_log.info("cron item ok")
    return result


def cron_commit_actor(operation: str) -> CommitActor:
  """The commit actor a cron job's commits record: type 'cron', and the operation name (e.g. 'cron.accrual_postings')
  as the label, so the behandlingshistorik names the job that posted a verifikat. commit_method stays NULL for it."""
  return CommitActor(type="cron", label=operation)


# What the ledger's close and the error flush may take at most once the body has returned.
FLUSH_WAIT_MS = 2_000
# Kept free before the job's limit for the end of the run itself.
ANSWER_MARGIN_MS = 2_000
# The close gets at least this, even late: an unclosed row would be read as a killed run.
MIN_CLOSE_WAIT_MS = 1_000


def _now_ms() -> float:
  return time.time() * 1000


def _wait_left(cap_ms: int, run_end: float | None, floor_ms: int = 0) -> int:
  """How long the bookkeeping after the body may still wait: its own cap, but never past the job's limit less a
  margin, so a job that finished its work in time is not killed by the ledger's close or the flush."""
  if run_end is None:
    return cap_ms
  return round(max(floor_ms, min(cap_ms, run_end - ANSWER_MARGIN_MS - _now_ms())))


def _summary(result: Any) -> Any:
  """What the job returned, for the ledger: the result (its `data` when it has one), when it is JSON that fits."""
  try:
    text = js_stringify(result)
  except (TypeError, ValueError):
    # The summary is a convenience: a result that does not read as JSON is recorded without one.
    return None
  if len(text) > MAX_SUMMARY_BYTES:
    return None
  return result["data"] if isinstance(result, dict) and "data" in result else result


def with_cron_context[R](
  operation: str, *, require_extension: str | None = None
) -> Callable[[Callable[[CronContext], Awaitable[R]]], Callable[[], Awaitable[R]]]:
  """Wrap a cron actor body: open the run's trace and ledger row, bind the run's request id, trace and operation to
  its logger, run the body as the job's commit actor, and log start, completion (with the duration) and failure. The
  body receives the CronContext; the wrapped actor takes no arguments. `require_extension` names the integration the
  cron runs: when this installation does not run it, the body is skipped."""

  def decorate(handler: Callable[[CronContext], Awaitable[R]]) -> Callable[[], Awaitable[R]]:
    async def handle(trace_id: str) -> Any:
      request_id = generate_request_id("cron")
      start = _now_ms()
      log: Logger = structlog.get_logger(f"cron/{operation}").bind(requestId=request_id, traceId=trace_id, operation=operation)
      log.info("cron run started")
      scheduled = scheduled_job_for(operation)
      limit_ms = scheduled.max_duration_seconds * 1000 if scheduled is not None else None
      run: CronRun | None = await start_cron_run({"path": operation, "operation": operation, "limit_ms": limit_ms, "request_id": request_id})
      run_end = start + limit_ms if limit_ms is not None else None

      def close_wait() -> int:
        return _wait_left(LEDGER_CLOSE_BUDGET_MS, run_end, MIN_CLOSE_WAIT_MS)

      def flush_wait() -> int:
        return _wait_left(FLUSH_WAIT_MS, run_end)

      def duration() -> int:
        return round(_now_ms() - start)

      ctx = CronContext(request_id=request_id, log=log, started_at=round(start))
      try:
        if require_extension and not extension_registry.get(require_extension):
          log.info(f"{require_extension} extension is not enabled; cron skipped")
          # A skip is a run: the schedule called the job and the job answered.
          finish = {"status": "ok", "http_status": 200, "duration_ms": duration(), "summary": {"skipped": True, "reason": "extension_disabled"}}
          await finish_cron_run(run, finish, None, close_wait())  # type: ignore[arg-type]
          return {"skipped": True, "reason": "extension_disabled", "processed": 0}

        async def body() -> R:
          return await handler(ctx)

        result = await run_with_actor(cron_commit_actor(operation), body)
      except Exception as err:
        duration_ms = duration()
        log.exception("cron run failed", durationMs=duration_ms)
        await finish_cron_run(
          run, {"status": "failed", "http_status": None, "duration_ms": duration_ms, "error": f"{type(err).__name__}: {err}"}, None, close_wait()
        )
        await flush_observability(flush_wait())
        raise
      duration_ms = duration()
      log.info("cron run completed", durationMs=duration_ms)
      summary = _summary(result) if run is not None else None
      await finish_cron_run(run, {"status": "ok", "http_status": None, "duration_ms": duration_ms, "summary": summary}, None, close_wait())
      await flush_observability(flush_wait())
      return result

    @functools.wraps(handler)
    async def wrapped() -> R:
      trace_id = new_trace_id()
      return await run_with_trace(trace_id, lambda: handle(trace_id))

    return wrapped

  return decorate
