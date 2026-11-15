"""PostHog analytics, server side (ports of lib/analytics/{enabled,identity-hash,posthog-server,posthog-observability}.ts
and the onRequestError hook of src/instrumentation.ts). The browser half lives in apps/web/src/lib/analytics/."""

from api.common.analytics.enabled import POSTHOG_TOKEN_SETTING, is_analytics_enabled, warn_if_analytics_misconfigured
from api.common.analytics.identity_hash import compute_identity_hash
from api.common.analytics.posthog_observability import PostHogSink, posthog_sink
from api.common.analytics.posthog_server import aflush_analytics, flush_analytics, get_posthog_server

__all__ = [
  "POSTHOG_TOKEN_SETTING",
  "PostHogSink",
  "compute_identity_hash",
  "aflush_analytics",
  "flush_analytics",
  "get_posthog_server",
  "is_analytics_enabled",
  "posthog_sink",
  "warn_if_analytics_misconfigured",
]
