"""Small shared helpers. sleep, chunk, is_valid_exchange_rate, with_timeout and to_single_line are the port of the
rest of src/lib/utils.ts (platform.api.06, to_single_line platform.delta.07; its formatters are in api.common.format,
`cn` is the web app's)."""

import asyncio
import math
import uuid
from collections.abc import Awaitable, Sequence
from datetime import UTC, datetime
from typing import Any

from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_regex import js_re
from api.common.zod import js_trim

__all__ = [
  "TimeoutAfterError",
  "chunk",
  "generate_uuid",
  "is_sane_date_string",
  "is_valid_exchange_rate",
  "make_timezone_naive",
  "sleep",
  "to_single_line",
  "unix_to_db_time",
  "utc_now",
  "with_timeout",
]


def utc_now() -> datetime:
  return datetime.now(UTC)


def make_timezone_naive(dt: datetime) -> datetime:
  """Convert timezone-aware datetime to timezone-naive UTC datetime."""
  if dt.tzinfo is not None:
    # Convert to UTC and remove timezone info
    return dt.astimezone().replace(tzinfo=None)
  return dt


def unix_to_db_time(unix_timestamp: int) -> datetime:
  dt_utc = datetime.fromtimestamp(unix_timestamp, tz=UTC)
  return dt_utc.replace(tzinfo=None)


def generate_uuid() -> uuid.UUID:
  return uuid.uuid4()


async def sleep(ms: float) -> None:
  """Resolve after `ms` milliseconds."""
  await asyncio.sleep(ms / 1000)


def chunk[T](items: Sequence[T], size: int) -> list[list[T]]:
  """Split `items` into consecutive slices of at most `size` elements."""
  return [list(items[i : i + size]) for i in range(0, len(items), size)]


def is_valid_exchange_rate(rate: Any) -> bool:
  """The shared FX-rate bound 0 < rate < 100000 (the UI, the RPCs and the invoices/supplier_invoices CHECKs)."""
  if rate is None or isinstance(rate, bool):
    return False
  value = float(rate)  # a JS number: NaN compares false both ways
  return value > 0 and value < 100000


class TimeoutAfterError(Exception):
  """The plain JS Error with_timeout rejects with: 'Timeout after <ms>ms'."""

  js_name = "Error"


def _js_ms(ms: float) -> str:
  if isinstance(ms, float) and math.isfinite(ms) and ms.is_integer():
    return str(int(ms))
  return str(ms)


async def with_timeout[T](awaitable: Awaitable[T], ms: float) -> T:
  """Wait for `awaitable` against a wall-clock budget. When the budget elapses only the waiting stops: the work
  itself runs on to completion (a slow AI turn finishing later still warms its own cache)."""
  task = asyncio.ensure_future(awaitable)
  done, _ = await asyncio.wait({task}, timeout=ms / 1000)
  if not done:
    # Retrieve a later failure so it is not reported as never retrieved; the TS promise's rejection was ignored too.
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    raise TimeoutAfterError(f"Timeout after {_js_ms(ms)}ms")
  return task.result()


_WHITESPACE_RUN = js_re(r"\s+")


def to_single_line(text: str | None) -> str:
  """Collapse a possibly multi-line description to one line. Line descriptions may carry line breaks (the editor
  allows them so the PDF breaks where the user wants); every consumer that is a single-line field by format (Peppol
  cbc:Name, journal entry and SIE texts) goes through this."""
  return js_trim(_WHITESPACE_RUN.sub(" ", text or ""))
