"""Provider-agnostic observability sink (port of lib/observability/sink.ts).

Call sites (mainly api.common.logger) talk to a small stable interface; a vendor adapter is registered once at
startup (api.common.observability.init: the PostHog adapter when analytics is enabled). Until one is registered the
sink is a no-op, so core and self-hosted runs ship nothing to a third party.

What an adapter implements (`ObservabilitySink`):

- `capture_exception(error, context)` and `capture_message(message, level, context)` are SYNCHRONOUS and MUST NOT
  RAISE. They are called from logging paths inside request handlers, cron loops and the bookkeeping engine; a slow
  or raising sink would become an outage in the accounting path. Queue internally and ship in the background. (The
  wrappers here also guard with try/except, but do not rely on that.)
- `error` is NEVER a live exception. It arrives serialized and redacted as `{name, message, stack, code?}` (or an
  arbitrary redacted value when a non-exception was reported).
- `context` is a flat bag of ALREADY-REDACTED values. Reserved keys an adapter maps onto vendor concepts: release,
  environment, runtime, module, operation, requestId, companyId, userId, logMessage, alert, cron.
- `flush(timeout_ms)` returns True when the queue drained, False on timeout. It must never raise.
- The adapter owns its own sampling, rate limiting and grouping; this layer deliberately does not dedupe.

GDPR (non-negotiable): every public entry point here runs `redact()` before the sink sees anything, so no path from
application data to a vendor skips the personnummer regex and the key denylist. Do not optimise away the second
redaction pass on records the logger already cleaned (redaction is idempotent and costs only on the error path).

Environment (Accounted's names in brackets): `FORTKNOX_OBSERVABILITY_RELEASE` [OBSERVABILITY_RELEASE], then
`FORTKNOX_RELEASE` [NEXT_PUBLIC_BUILD_ID, VERCEL_GIT_COMMIT_SHA] for the release tag;
`FORTKNOX_OBSERVABILITY_ENVIRONMENT` [OBSERVABILITY_ENVIRONMENT], then `FORTKNOX_ENV` [VERCEL_ENV, NODE_ENV] for the
environment tag. Read on every call.
"""

import asyncio
from typing import Any, Literal, Protocol

from api.common.observability.redact import redact, redact_string
from api.settings import settings

type ObservabilityLevel = Literal["debug", "info", "warning", "error"]
"""Severity as the sink sees it. Maps onto every vendor's level vocabulary."""

type ObservabilityContext = dict[str, Any]
"""Flat bag of already-redacted structured fields. See the module docstring for reserved keys."""


class ObservabilitySink(Protocol):
  @property
  def name(self) -> str:
    """Adapter name, used by `is_observability_configured()` and diagnostics."""
    ...

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None: ...

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None: ...

  async def flush(self, timeout_ms: int | None = None) -> bool: ...


class _NoopSink:
  """Drops everything. Silent rather than printing: the logger has already written the record to the console."""

  name = "noop"

  def capture_exception(self, error: Any, context: ObservabilityContext) -> None:
    pass

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    pass

  async def flush(self, timeout_ms: int | None = None) -> bool:
    return True


noop_sink: ObservabilitySink = _NoopSink()

_active_sink: ObservabilitySink = noop_sink


def register_observability_sink(sink: ObservabilitySink) -> None:
  """Register the vendor adapter. A second call replaces the first (last one wins)."""
  global _active_sink
  _active_sink = sink


def get_observability_sink() -> ObservabilitySink:
  return _active_sink


def is_observability_configured() -> bool:
  """False while the no-op default is installed, i.e. no provider is configured."""
  return _active_sink is not noop_sink


def reset_observability_sink() -> None:
  """Restore the no-op default. For tests and for disabling at runtime."""
  global _active_sink
  _active_sink = noop_sink


def get_release() -> str | None:
  """Release tag for every event, so a spike can be attributed to a deploy. None outside a deploy."""
  override = settings.OBSERVABILITY_RELEASE
  if override:
    return override
  release = settings.RELEASE
  return release if release else None


def get_environment() -> str:
  """production | development | testing, or an explicit override."""
  return settings.OBSERVABILITY_ENVIRONMENT or str(settings.ENV) or "development"


def _enrich(context: ObservabilityContext | None) -> ObservabilityContext:
  """Redact caller-supplied context, then stamp the reserved fields AFTER the spread, so a caller cannot override
  the release/environment tagging with a key of the same name."""
  safe = redact(context or {}) or {}
  return {
    **safe,
    "release": get_release(),
    "environment": get_environment(),
    # Accounted's `typeof window === 'undefined'`; this process is always the server.
    "runtime": "server",
  }


def capture_exception(error: Any, context: ObservabilityContext | None = None) -> None:
  """Report a failure to the configured provider. Redacts the error and the context first. Never raises."""
  try:
    _active_sink.capture_exception(redact(error), _enrich(context))
  except Exception:
    pass  # A failing provider must never surface as an application error.


def capture_message(message: str, level: ObservabilityLevel = "error", context: ObservabilityContext | None = None) -> None:
  """Report a noteworthy event that has no exception attached. Redacts the message and the context first. Never
  raises."""
  try:
    _active_sink.capture_message(redact_string(message), level, _enrich(context))
  except Exception:
    pass  # A failing provider must never surface as an application error.


async def flush_observability(timeout_ms: int = 2000) -> bool:
  """Drain the provider's queue. Long-running paths that must not lose their last events (crons, workers) await
  this before returning. False if the provider timed out or raised; never raises.

  The timeout is kept here, not left to the adapter: an adapter that ignores it (a provider client with its own
  retries) would hold the answer of every job that awaits this for as long as the provider is slow. As the TS's
  Promise.race, the adapter's flush is not cancelled at the timeout: it goes on draining in the background."""
  try:
    task = asyncio.ensure_future(_active_sink.flush(timeout_ms))
    done, _ = await asyncio.wait({task}, timeout=timeout_ms / 1000)
    if not done:
      # A later failure is retrieved so it is not reported as never retrieved.
      task.add_done_callback(lambda t: t.cancelled() or t.exception())
      return False
    return task.result()
  except Exception:
    # Contract: never raises. A flush that failed is a flush that did not drain.
    return False
