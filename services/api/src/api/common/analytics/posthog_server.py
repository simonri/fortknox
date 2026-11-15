"""Server-side PostHog client (port of lib/analytics/posthog-server.ts).

Accounted ran on Vercel functions, torn down per invocation, so it sent every capture at once (flushAt 1) and
awaited a flush before returning. The API is a long-lived process, but the same settings keep an error captured
right before a deploy restart from being lost. aflush_analytics() is the drain async callers await;
flush_analytics() is its blocking form.

None when analytics is off (self-hosted, or no token), so callers degrade to a no-op.
"""

import asyncio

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
      # flush_at=1 sends each capture on its own, as posthog-node's flushAt 1 did. flush_interval stays at
      # posthog-python's default (0.5 s): it is the consumer thread's queue wait, and 0 makes that thread spin.
      flush_at=1,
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


async def aflush_analytics() -> None:
  """flush_analytics() off the event loop: Posthog.flush blocks on the network (Accounted awaited the flush)."""
  if _client is None:
    return
  await asyncio.to_thread(flush_analytics)


def reset_posthog_server_for_tests() -> None:
  global _client
  _client = None
