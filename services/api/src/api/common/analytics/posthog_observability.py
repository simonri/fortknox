"""PostHog adapter for the provider-agnostic observability sink (port of lib/analytics/posthog-observability.ts).

Registering it (api.common.observability.init, lib/init.ts: when analytics is enabled) makes
every error-level log line and anything flagged `alert` land in PostHog Error Tracking, correlated with the log
line's request context.

Redaction happens before an adapter is called, so this forwards what it is given and never reaches for un-redacted
sources. The sink hands over redact()'s serialized dict, never a live exception: wrapping it as Exception(str(error))
sent every logged error as one "[object Object]"-like issue, so redacted_error rebuilds a real exception from its
fields. capture_exception/capture_message are synchronous and never raise; flush is the drain and never raises
either.
"""

from typing import Any

from api.common.analytics.posthog_server import aflush_analytics, get_posthog_server
from api.common.observability.redact import redacted_error
from api.common.observability.sink import ObservabilityContext, ObservabilityLevel

# The distinct id of a record with no user (a cron, a webhook, a migration run). Without one PostHog gives an exception
# a fresh id per event, so every event counted as another affected user.
SERVER_DISTINCT_ID = "server"


def _to_properties(context: ObservabilityContext, extra: dict[str, Any] | None = None) -> dict[str, Any]:
  """PostHog Error Tracking has no severity axis, so the level rides as a property."""
  return {**context, **(extra or {})}


def _distinct_id_from(context: ObservabilityContext) -> str | None:
  """`distinct_id` is a reserved context key the logger sets when a request has an identified user. Without it
  PostHog attributes the event to a generated id per event, which fragments the error's person view."""
  for key in ("distinct_id", "user_id", "userId"):
    if key in context and context[key] is not None:
      raw = context[key]
      return raw if isinstance(raw, str) and raw else None
  return None


class PostHogSink:
  name = "posthog"

  def capture_exception(self, error: object, context: ObservabilityContext) -> None:
    try:
      posthog = get_posthog_server()
      if posthog is None:
        return
      exception = redacted_error(error)
      extra = {"error_code": exception.code} if exception.code is not None else None
      posthog.capture_exception(exception, distinct_id=_distinct_id_from(context) or SERVER_DISTINCT_ID, properties=_to_properties(context, extra))
    except Exception:
      pass  # Contract: must not raise.

  def capture_message(self, message: str, level: ObservabilityLevel, context: ObservabilityContext) -> None:
    try:
      posthog = get_posthog_server()
      if posthog is None:
        return
      # PostHog requires a distinct id; fall back to a stable server marker rather than a per-event id, which
      # would create a new person for every log line.
      posthog.capture(
        "$log",
        distinct_id=_distinct_id_from(context) or SERVER_DISTINCT_ID,
        properties=_to_properties(context, {"message": message, "level": level}),
      )
    except Exception:
      pass  # Contract: must not raise.

  async def flush(self, timeout_ms: int | None = None) -> bool:
    """The TS adapter's flush() takes no timeout (the sink passes one and JS drops it); the drain is the client's."""
    try:
      await aflush_analytics()
      return True
    except Exception:
      return False  # Contract: must never raise.


posthog_sink = PostHogSink()
