"""AbortSignal / AbortController for asyncio, the cancellation surface the ported HTTP helpers speak
(api.common.fetch, fetch_with_timeout, safe_fetch, execution_budget).

The TS code composes cancellation as signals (`AbortSignal.timeout`, `AbortSignal.any`, a controller per deadline)
and lets each awaited operation honour the signal it was given. `race_signal(awaitable, signal)` is that honouring
for a Python awaitable: it runs the awaitable as a task, and when the signal fires first it cancels the task and
raises the signal's reason, as a fetch rejects with `signal.reason`.

Reasons default to DOMExceptions as the platform makes them: `AbortError` for `controller.abort()`, `TimeoutError`
for `AbortSignal.timeout(ms)`.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from api.common.js_error import UNDEFINED


class DOMException(Exception):
  """A DOMException: its `name` ('AbortError', 'TimeoutError') is what callers test, as in JS."""

  def __init__(self, message: str = "", name: str = "Error") -> None:
    super().__init__(message)
    self.message = message
    self.name = name


def abort_error() -> DOMException:
  return DOMException("This operation was aborted", "AbortError")


def timeout_error() -> DOMException:
  return DOMException("The operation was aborted due to timeout", "TimeoutError")


class AbortSignal:
  def __init__(self) -> None:
    self.aborted = False
    self.reason: Any = UNDEFINED
    self._listeners: list[Callable[[], None]] = []

  def add_event_listener(self, listener: Callable[[], None]) -> None:
    if not self.aborted:
      self._listeners.append(listener)

  def remove_event_listener(self, listener: Callable[[], None]) -> None:
    if listener in self._listeners:
      self._listeners.remove(listener)

  def _abort(self, reason: Any) -> None:
    if self.aborted:
      return
    self.aborted = True
    self.reason = reason
    listeners, self._listeners = self._listeners, []
    for listener in listeners:
      listener()

  def throw_if_aborted(self) -> None:
    if self.aborted:
      raise as_exception(self.reason)

  @staticmethod
  def timeout(ms: float) -> "AbortSignal":
    """A signal that aborts with a TimeoutError DOMException after `ms` (needs a running loop)."""
    signal = AbortSignal()
    asyncio.get_running_loop().call_later(max(0.0, ms / 1000), lambda: signal._abort(timeout_error()))
    return signal

  @staticmethod
  def any(signals: Iterable["AbortSignal"]) -> "AbortSignal":
    """A signal that aborts when the first of `signals` does, with that signal's reason."""
    combined = AbortSignal()
    sources = list(signals)
    for source in sources:
      if source.aborted:
        combined._abort(source.reason)
        return combined
    for source in sources:
      source.add_event_listener(lambda source=source: combined._abort(source.reason))
    return combined


class AbortController:
  def __init__(self) -> None:
    self.signal = AbortSignal()

  def abort(self, reason: Any = UNDEFINED) -> None:
    self.signal._abort(abort_error() if reason is UNDEFINED else reason)


def as_exception(reason: Any) -> BaseException:
  """What a rejection with `reason` raises in Python: the reason itself when it is an exception."""
  if isinstance(reason, BaseException):
    return reason
  error = Exception(str(reason))
  error.reason = reason  # type: ignore[attr-defined]
  return error


async def race_signal[T](awaitable: Awaitable[T], signal: AbortSignal | None) -> T:
  """Await `awaitable`, unless `signal` aborts first: then the work is cancelled and the signal's reason raised."""
  if signal is None:
    return await awaitable
  if signal.aborted:
    if asyncio.iscoroutine(awaitable):
      awaitable.close()
    raise as_exception(signal.reason)
  task = asyncio.ensure_future(awaitable)
  aborted = asyncio.get_running_loop().create_future()

  def on_abort() -> None:
    if not aborted.done():
      aborted.set_result(None)

  signal.add_event_listener(on_abort)
  try:
    await asyncio.wait({task, aborted}, return_when=asyncio.FIRST_COMPLETED)
  except asyncio.CancelledError:
    task.cancel()
    raise
  finally:
    signal.remove_event_listener(on_abort)
  if task.done():
    return task.result()
  task.cancel()
  # The work is being abandoned: wait for it to unwind, whatever it ends with (an outer cancel still propagates).
  await asyncio.gather(task, return_exceptions=True)
  raise as_exception(signal.reason)
