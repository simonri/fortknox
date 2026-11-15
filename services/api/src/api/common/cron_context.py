"""Run context for cron actors; port of src/lib/api/with-cron-context.ts.

Accounted's crons were HTTP routes guarded by CRON_SECRET. Fortknox's are Dramatiq actors fired by APScheduler
(PLAN 4.5): there is no request to authenticate, so the secret check is gone, and a failed run raises (the worker
records and retries it) instead of answering 500. What stays:

- a parent request id (`cron_<uuid>`) bound to every log line of one run, so a run's per-item lines can be grepped
  together;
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
from typing import Literal, TypedDict

import structlog

from api.logging import Logger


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


def with_cron_context[R](operation: str) -> Callable[[Callable[[CronContext], Awaitable[R]]], Callable[[], Awaitable[R]]]:
  """Wrap a cron actor body: bind the run's request id and operation to its logger, log start, completion (with
  the duration) and failure. The body receives the CronContext; the wrapped actor takes no arguments."""

  def decorate(handler: Callable[[CronContext], Awaitable[R]]) -> Callable[[], Awaitable[R]]:
    @functools.wraps(handler)
    async def wrapped() -> R:
      request_id = generate_request_id("cron")
      start = time.monotonic()
      log: Logger = structlog.get_logger(f"cron/{operation}").bind(requestId=request_id, operation=operation)
      log.info("cron run started")
      ctx = CronContext(request_id=request_id, log=log)
      try:
        result = await handler(ctx)
      except Exception:
        log.exception("cron run failed", durationMs=round((time.monotonic() - start) * 1000))
        raise
      log.info("cron run completed", durationMs=round((time.monotonic() - start) * 1000))
      return result

    return wrapped

  return decorate
