"""Observability: the one place errors leave this process for a human to see (port of lib/observability/index.ts).

The interface a vendor adapter satisfies, and the guarantees it honours, are documented in `sink.py`. In short:
write an object satisfying `ObservabilitySink`, register it once at startup (`register_observability_sink`, done by
api.common.init for PostHog), and nothing else changes: until then the sink is a no-op.

Almost nothing should call `capture_exception`/`capture_message` directly: log through `create_logger()`
(api.common.logger) or structlog, which forward every error record, plus anything flagged `alert=True`, with the
request context bound. Direct calls are for code with no logger in scope.
"""

from api.common.observability.sink import (
  ObservabilityContext,
  ObservabilityLevel,
  ObservabilitySink,
  capture_exception,
  capture_message,
  register_observability_sink,
)

__all__ = [
  "ObservabilityContext",
  "ObservabilityLevel",
  "ObservabilitySink",
  "capture_exception",
  "capture_message",
  "register_observability_sink",
]
