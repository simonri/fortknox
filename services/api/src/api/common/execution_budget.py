"""Execution deadlines that reach the actual work (port of lib/http/execution-budget.ts).

A deadline is a deferral, never an authentication or provider failure: work past it raises
`ExecutionBudgetExceeded(stage)`. Provider clients are singletons, so the budget lives in a request-local scope (a
ContextVar, the TS's AsyncLocalStorage: each asyncio task copies its context, so concurrent invocations stay
independent) rather than on those shared clients. Deadlines are epoch milliseconds, as `Date.now()`.

The helpers make each kind of wait honour the budget: `fetch_in_execution_budget` (the request and its body),
`query_in_execution_budget` (a database call), `wait_in_execution_budget` (a retry delay) and
`wait_for_execution_turn` (a queued turn).
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass

import httpx

from api.common import fetch as fetch_module
from api.common.abort import AbortController, AbortSignal, race_signal
from api.common.fetch import FetchInit
from api.common.js_error import database_error_fields


class ExecutionBudgetExceeded(Exception):
  """A work deadline is a deferral, never an authentication or provider failure."""

  name = "ExecutionBudgetExceeded"
  js_name = "ExecutionBudgetExceeded"

  def __init__(self, stage: str) -> None:
    super().__init__(f"Execution budget exhausted during {stage}")
    self.stage = stage


@dataclass(frozen=True, slots=True)
class ExecutionBudget:
  deadline: float
  stage: str
  signal: AbortSignal


_budgets: ContextVar[ExecutionBudget | None] = ContextVar("execution_budget", default=None)


def _now_ms() -> float:
  return time.time() * 1000


def current_execution_budget() -> ExecutionBudget | None:
  return _budgets.get()


def execution_budget_signal() -> AbortSignal | None:
  check_execution_budget()
  budget = _budgets.get()
  return budget.signal if budget else None


def check_execution_budget() -> None:
  budget = _budgets.get()
  if budget and (budget.signal.aborted or _now_ms() >= budget.deadline):
    raise ExecutionBudgetExceeded(budget.stage)


async def with_execution_deadline[T](deadline: float, stage: str, operation: Callable[[], Awaitable[T]]) -> T:
  """Run `operation` under a budget ending at `deadline` (epoch ms), or at the enclosing budget's end if sooner."""
  parent = _budgets.get()
  end = min(deadline, parent.deadline if parent else math.inf)
  if _now_ms() >= end or (parent and parent.signal.aborted):
    raise ExecutionBudgetExceeded(stage)
  controller = AbortController()
  signal = AbortSignal.any([parent.signal, controller.signal]) if parent else controller.signal
  timer = asyncio.get_running_loop().call_later(max(0.0, (end - _now_ms()) / 1000), lambda: controller.abort(ExecutionBudgetExceeded(stage)))
  token = _budgets.set(ExecutionBudget(deadline=end, stage=stage, signal=signal))
  try:
    return await operation()
  finally:
    _budgets.reset(token)
    timer.cancel()
    controller.abort(ExecutionBudgetExceeded(stage))


async def fetch_in_execution_budget(url: str, init: FetchInit | None = None) -> httpx.Response:
  """Fetch with the budget's signal attached, which keeps it attached while the caller consumes the body too."""
  check_execution_budget()
  budget = _budgets.get()
  init = init or {}
  own = init.get("signal")
  signal = (AbortSignal.any([budget.signal, own]) if own is not None else budget.signal) if budget else own
  try:
    return await fetch_module.fetch(url, {**init, **({"signal": signal} if signal is not None else {})})
  except Exception:
    check_execution_budget()
    raise


_QUERY_CANCELED = "57014"


async def query_in_execution_budget[T](query: Awaitable[T]) -> T:
  """A database call bounded by the budget: cancelled when the budget aborts (a cancelled write may have
  committed). A statement timeout (57014) inside a budget is a deferral too. Where supabase-js returned the
  cancellation as `{error: {code}}`, the driver raises it; both shapes are read."""
  check_execution_budget()
  budget = _budgets.get()
  try:
    result = await race_signal(query, budget.signal if budget else None)
    check_execution_budget()
    error = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
    code = error.get("code") if isinstance(error, dict) else getattr(error, "code", None)
    if budget and code == _QUERY_CANCELED:
      raise ExecutionBudgetExceeded(budget.stage)
    return result
  except ExecutionBudgetExceeded:
    raise
  except Exception as error:
    check_execution_budget()
    fields = database_error_fields(error)
    if budget and fields is not None and fields["code"] == _QUERY_CANCELED:
      raise ExecutionBudgetExceeded(budget.stage) from error
    raise


async def wait_in_execution_budget(ms: float) -> None:
  """Do not start a delay that cannot fit; cancellation also stops it."""
  check_execution_budget()
  budget = _budgets.get()
  if budget and ms >= budget.deadline - _now_ms():
    raise ExecutionBudgetExceeded(budget.stage)
  if budget is None:
    await asyncio.sleep(max(0.0, ms) / 1000)
  else:
    try:
      await race_signal(asyncio.sleep(max(0.0, ms) / 1000), budget.signal)
    except Exception as error:
      raise ExecutionBudgetExceeded(budget.stage) from error
  check_execution_budget()


async def wait_for_execution_turn[T](turn: Awaitable[T]) -> T:
  """Only for queued work that checks the budget before it eventually starts: stop waiting when the budget aborts
  (the turn itself is not cancelled, as the TS only detaches from its promise)."""
  budget = _budgets.get()
  if budget is None:
    return await turn
  check_execution_budget()
  future = asyncio.ensure_future(turn)
  aborted = asyncio.get_running_loop().create_future()

  def on_abort() -> None:
    if not aborted.done():
      aborted.set_result(None)

  budget.signal.add_event_listener(on_abort)
  try:
    await asyncio.wait({future, aborted}, return_when=asyncio.FIRST_COMPLETED)
  finally:
    budget.signal.remove_event_listener(on_abort)
  if future.done():
    return future.result()
  raise ExecutionBudgetExceeded(budget.stage)
