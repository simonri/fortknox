"""Retry with backoff for provider calls (port of src/lib/providers/retry.ts, ported early by import_export.api.03)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from api.common.execution_budget import ExecutionBudgetExceeded, check_execution_budget, wait_in_execution_budget


@dataclass(frozen=True, slots=True)
class RetryOptions:
  max_attempts: int = 3
  initial_delay_ms: float = 1000
  max_delay_ms: float = 30_000
  backoff_multiplier: float = 2
  should_retry: Callable[[Exception, int], bool] | None = None
  get_delay_ms: Callable[[Exception, int], float | None] | None = None
  """A custom delay for this error, or None for the default backoff."""


async def with_retry[T](fn: Callable[[], Awaitable[T]], options: RetryOptions | None = None) -> T:
  """Run `fn` until it succeeds, every delay inside the execution budget."""
  opts = options or RetryOptions()
  attempt = 1
  while True:
    check_execution_budget()
    try:
      return await fn()
    except ExecutionBudgetExceeded:
      raise
    except Exception as error:
      check_execution_budget()
      if attempt >= opts.max_attempts or (opts.should_retry is not None and not opts.should_retry(error, attempt)):
        raise
      custom = opts.get_delay_ms(error, attempt) if opts.get_delay_ms is not None else None
      delay = custom if custom is not None else min(opts.initial_delay_ms * opts.backoff_multiplier ** (attempt - 1), opts.max_delay_ms)
    await wait_in_execution_budget(delay)
    attempt += 1
