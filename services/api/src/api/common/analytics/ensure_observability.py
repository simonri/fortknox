"""PostHog Error Tracking for every server entry, once per process (port of lib/analytics/ensure-observability.ts,
ported early by platform.delta.07 for lib/init.ts at f55bc8614)."""

import importlib
from typing import Any

from api.common.analytics.enabled import is_analytics_enabled
from api.common.observability.sink import ObservabilityContext, ObservabilityLevel, ObservabilitySink, register_observability_sink

_ADAPTER_MODULE = "api.common.analytics.posthog_observability"


class _LazyPostHogSink:
  """The PostHog adapter (api.common.analytics.posthog_observability), loaded on the first event it has to ship, so a
  process that logs no error never loads it. A failed load drops what it carried and the next capture tries again.
  The load is synchronous here, so a capture ships before it returns; flush() drains whatever was loaded."""

  name = "posthog"

  def __init__(self) -> None:
    self._loaded: ObservabilitySink | None = None

  def _load(self) -> ObservabilitySink:
    if self._loaded is None:
      self._loaded = importlib.import_module(_ADAPTER_MODULE).posthog_sink
    return self._loaded

  def _ship(self, send: Any) -> None:
    try:
      sink = self._load()
    except Exception:
      return
    send(sink)

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    self._ship(lambda sink: sink.capture_exception(error, context))

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    self._ship(lambda sink: sink.capture_message(message, level, context))

  async def flush(self, timeout_ms: int | None = None) -> bool:
    if self._loaded is None:
      return True
    try:
      return await self._loaded.flush(timeout_ms)
    except Exception:
      return False  # Contract: must never raise.


def create_lazy_posthog_sink() -> ObservabilitySink:
  return _LazyPostHogSink()


_ensured = False


def ensure_observability() -> None:
  """Turn api.common.observability from a no-op into PostHog Error Tracking, once per process. Gated, so with no
  token (core, CI, self-hosted) the sink stays the no-op and PostHog is never constructed and never contacted.

  Covers what the request error hook cannot: error-level lines written through create_logger() for errors that were
  caught and handled."""
  global _ensured
  if _ensured:
    return
  _ensured = True
  if is_analytics_enabled():
    register_observability_sink(create_lazy_posthog_sink())
