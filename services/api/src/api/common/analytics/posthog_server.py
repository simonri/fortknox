"""Server-side PostHog client (port of lib/analytics/posthog-server.ts).

Accounted ran on Vercel functions, torn down per invocation, so it sent every capture at once (flushAt 1) and
awaited a flush before returning. The API is a long-lived process, but the same settings keep an error captured
right before a deploy restart from being lost, and flush_analytics() stays the drain callers use.

None when analytics is off (self-hosted, or no token), so callers degrade to a no-op.
"""

from posthog import Posthog

from api.common.analytics.enabled import is_analytics_enabled
from api.settings import settings

_client: Posthog | None = None


def get_posthog_server() -> Posthog | None:
  global _client
  if not is_analytics_enabled():
    return None
  if _client is None:
    _client = Posthog(
      settings.POSTHOG_PROJECT_TOKEN,
      # Server-side traffic is not ad-blocked, so it talks to PostHog directly; the EU host is the default.
      host=settings.POSTHOG_HOST or "https://eu.i.posthog.com",
      flush_at=1,
      flush_interval=0,
      enable_exception_autocapture=True,
    )
  return _client


def flush_analytics() -> None:
  """Drain queued events. Telemetry never fails a real request."""
  if _client is None:
    return
  try:
    _client.flush()
  except Exception:
    pass


def reset_posthog_server_for_tests() -> None:
  global _client
  _client = None
