"""Process initialization (port of lib/init.ts, what is left of it in Fortknox).

Accounted's `ensureInitialized()` did six things on the first request of a cold start. In Fortknox:

- validate the environment: `api.settings` (pydantic settings, validated at import; the Supabase and CRON_SECRET
  variables have no counterpart, and the extension variables are each module's own settings);
- wire the extension context factory and load extensions: gone, former extensions are modules (PLAN 4.8);
- register the core event handlers (supplier invoice, event log, document read, webhooks): each module's
  `handlers.py`, imported by `api.events.registry` at import time (PLAN 4.5), which removes the "forgot
  ensureInitialized" class of bugs by construction;
- register the configured Peppol transports: invoicing, with its transports port;
- register the observability sink when analytics is enabled: here.

`ensure_initialized()` is called once by the API app and by the worker at startup. Idempotent.
"""

from api.common.analytics.enabled import is_analytics_enabled
from api.common.analytics.posthog_observability import posthog_sink
from api.common.observability.sink import register_observability_sink

_initialized = False


def ensure_initialized() -> None:
  global _initialized
  if _initialized:
    return
  # Turns api.common.observability from a no-op into PostHog Error Tracking. Gated, so with no token (core, CI,
  # self-hosted) the sink stays the no-op and PostHog is never constructed and never contacted.
  if is_analytics_enabled():
    register_observability_sink(posthog_sink)
  _initialized = True
