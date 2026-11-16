"""Bounded fan-out over a set of companies (port of src/lib/portfolio/runner.ts).

One MCP or v1 request may run the same read for N companies. This runner keeps that inside every host's budget: a
small concurrency pool (never one database burst per company), a per-company timeout so one slow tenant cannot stall
the rest, and a total budget well under the request's limit. Results are collected with allSettled semantics: a
failure in one company is reported in its own row and never hides the others.

Pure orchestration: no database, no tool registry. The MCP tools and the v1 portfolio routes supply `invoke`. The
invocations run concurrently on one event loop, so they must not share one AsyncSession (each opens its own).

One difference from the TS: a company that times out has its invocation cancelled (asyncio.wait_for), where Promise.race
left it running in the background. The reported row is the same.
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from api.common.js_json import js_number, js_stringify


@dataclass(frozen=True, slots=True)
class RunnerCompany:
  company_id: str
  name: str


@dataclass(frozen=True, slots=True)
class RunnerError:
  code: str
  message: str


@dataclass(frozen=True, slots=True)
class RunnerRow[T]:
  company: RunnerCompany
  ok: bool
  elapsed_ms: float
  data: T | None = None
  error: RunnerError | None = None


@dataclass(frozen=True, slots=True)
class RunnerResult[T]:
  results: list[RunnerRow[T]]
  # Companies that were never started because the total budget ran out.
  skipped: list[RunnerCompany] = field(default_factory=list)
  succeeded: int = 0
  failed: int = 0
  elapsed_ms: float = 0


RUNNER_MAX_CONCURRENCY = 4
RUNNER_DEFAULT_PER_COMPANY_TIMEOUT_MS = 20_000
RUNNER_DEFAULT_TOTAL_TIMEOUT_MS = 120_000


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def _utf16_slice(value: str, end: int) -> str:
  """String.prototype.slice(0, end), counted in UTF-16 code units."""
  return value.encode("utf-16-le", "surrogatepass")[: end * 2].decode("utf-16-le", "surrogatepass")


class CompanyRunTimeoutError(Exception):
  code = "TIMEOUT"

  def __init__(self, company_id: str, ms: float) -> None:
    super().__init__(f"Company {company_id} did not answer within {js_number(ms)} ms")


def _error_shape(err: BaseException) -> RunnerError:
  """The error's own string `code` (else 'ERROR') and its message (else 'Unknown error'), cut to 500 characters."""
  code = getattr(err, "code", None)
  message = getattr(err, "message", None)
  if not isinstance(message, str) or not message:
    message = str(err)
  return RunnerError(
    code=code if isinstance(code, str) and code else "ERROR",
    message=_utf16_slice(message if message else "Unknown error", 500),
  )


def _now_ms() -> float:
  return time.time_ns() // 1_000_000


async def run_across_companies[T](
  companies: list[RunnerCompany],
  invoke: Callable[[RunnerCompany], Awaitable[T]],
  *,
  concurrency: float | None = None,
  per_company_timeout_ms: float | None = None,
  total_timeout_ms: float | None = None,
  now: Callable[[], float] | None = None,
) -> RunnerResult[T]:
  """Run `invoke` for every company with a bounded pool (default 4, hard cap 4). `results` follows the input order
  regardless of completion order, so a caller can zip it with its scope."""
  clock = now or _now_ms
  pool = max(1, min(RUNNER_MAX_CONCURRENCY, math.floor(concurrency if concurrency is not None else RUNNER_MAX_CONCURRENCY)))
  per_company = per_company_timeout_ms if per_company_timeout_ms is not None else RUNNER_DEFAULT_PER_COMPANY_TIMEOUT_MS
  total = total_timeout_ms if total_timeout_ms is not None else RUNNER_DEFAULT_TOTAL_TIMEOUT_MS
  started_at = clock()

  results: list[RunnerRow[T] | None] = [None] * len(companies)
  skipped: list[RunnerCompany] = []
  next_index = 0

  async def worker() -> None:
    nonlocal next_index
    while next_index < len(companies):
      index = next_index
      next_index += 1
      company = companies[index]
      if clock() - started_at >= total:
        skipped.append(company)
        continue
      company_started_at = clock()
      try:
        try:
          data = await asyncio.wait_for(invoke(company), per_company / 1000)
        except TimeoutError as e:
          raise CompanyRunTimeoutError(company.company_id, per_company) from e
        results[index] = RunnerRow(company=company, ok=True, data=data, elapsed_ms=clock() - company_started_at)
      except Exception as err:
        results[index] = RunnerRow(company=company, ok=False, error=_error_shape(err), elapsed_ms=clock() - company_started_at)

  await asyncio.gather(*(worker() for _ in range(min(pool, len(companies)))))

  settled = [row for row in results if row is not None]
  return RunnerResult(
    results=settled,
    skipped=skipped,
    succeeded=sum(1 for row in settled if row.ok),
    failed=sum(1 for row in settled if not row.ok),
    elapsed_ms=clock() - started_at,
  )


# Characters a summarised per-company payload may take before it is trimmed.
SUMMARY_MAX_CHARS = 4_000
# Characters a full per-company payload may take before it is trimmed.
FULL_MAX_CHARS = 20_000
# Rows kept from the first array in summary mode.
SUMMARY_ROW_LIMIT = 5


@dataclass(frozen=True, slots=True)
class SummarizedResult:
  data: Any
  truncated: bool


def summarize_company_result(value: Any, mode: Literal["summary", "full"]) -> SummarizedResult:
  """Reduce one company's tool result to what a cross-company answer needs.

  summary mode: keep scalar fields, a `summary`/`totals`/`period` object, and the first SUMMARY_ROW_LIMIT rows of the
  first array (with every array's length as `<key>_count`); `next` is dropped. full mode: the result unchanged. Both
  modes then cap the serialised size and set `truncated` when the cap hits, because a chat host cuts a tool result
  mid-JSON past roughly 25K tokens."""
  cap = SUMMARY_MAX_CHARS if mode == "summary" else FULL_MAX_CHARS
  data = value
  if mode == "summary" and isinstance(value, dict):
    compact: dict[str, Any] = {}
    first_array_kept = False
    for key, entry in value.items():
      if key == "next":
        continue
      if isinstance(entry, list):
        compact[f"{key}_count"] = len(entry)
        if not first_array_kept:
          compact[key] = entry[:SUMMARY_ROW_LIMIT]
          first_array_kept = True
        continue
      if isinstance(entry, dict):
        if key in ("summary", "totals", "period"):
          compact[key] = entry
        continue
      compact[key] = entry
    data = compact
  serialised = js_stringify(data)
  if _utf16_len(serialised) <= cap:
    return SummarizedResult(data, False)
  return SummarizedResult(
    {
      "preview": _utf16_slice(serialised, cap),
      "note": "Result trimmed to the per-company budget. Call the tool for this company alone for the full answer.",
    },
    True,
  )
