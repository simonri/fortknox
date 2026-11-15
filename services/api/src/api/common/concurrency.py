"""Bounded-concurrency map; port of src/lib/concurrency.ts."""

import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence


async def map_with_concurrency[T, R](items: Sequence[T], limit: float, fn: Callable[[T, int], Awaitable[R]]) -> list[R]:
  """Map over `items` with a bounded worker pool, preserving input order in the result list.

  A small pool keeps the load bounded (never an unbounded gather over 100 rows) while finishing in a few round
  trips. `fn` is expected to handle its own errors and return a result value; an exception from `fn` fails the
  whole map with that exception, like Promise.all (the other workers are not cancelled: they run to completion).
  """
  if not math.isfinite(limit) or limit < 1:
    raise ValueError(f"mapWithConcurrency: limit must be >= 1, got {_js_number_text(limit)}")
  out: list[R] = [None] * len(items)  # type: ignore[list-item]
  next_index = 0

  async def worker() -> None:
    nonlocal next_index
    while True:
      i = next_index
      next_index += 1
      if i >= len(items):
        return
      out[i] = await fn(items[i], i)

  # Array.from({length: Math.min(limit, items.length)}) truncates a fractional length (ToLength).
  tasks = [asyncio.ensure_future(worker()) for _ in range(int(min(limit, len(items))))]
  # Like Promise.all: the first failure fails the map, and the other workers keep running to completion.
  await asyncio.gather(*tasks)
  return out


def _js_number_text(value: float) -> str:
  from api.common.js_json import js_number

  if math.isnan(value):
    return "NaN"
  if math.isinf(value):
    return "Infinity" if value > 0 else "-Infinity"
  return js_number(value)
