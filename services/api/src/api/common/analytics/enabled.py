"""PostHog analytics gate (port of lib/analytics/enabled.ts).

Analytics is a HOSTED-ONLY feature. Self-hosted deployments never send to PostHog: an AGPL operator running their
own instance should not have their users' behaviour shipped to our project. Self-hosted short-circuits first, then
the project token decides.
"""

import structlog

from api.logging import Logger
from api.settings import Environment, settings

log: Logger = structlog.get_logger()

POSTHOG_TOKEN_SETTING = "FORTKNOX_POSTHOG_PROJECT_TOKEN"


def is_analytics_enabled() -> bool:
  if settings.is_self_hosted():
    return False
  return bool(settings.POSTHOG_PROJECT_TOKEN)


def warn_if_analytics_misconfigured() -> bool:
  """A missing token must never break the app, but it must not fail silently either: without it every capture is
  dropped and the integration looks healthy while zero events arrive. So warn loudly in development and stay a no-op
  in production. True when the caller should go on with initialisation."""
  if is_analytics_enabled():
    return True
  # Self-hosted is a deliberate off, not a misconfiguration: stay quiet.
  if settings.is_self_hosted():
    return False
  if settings.ENV == Environment.development:
    log.warning(
      f"{POSTHOG_TOKEN_SETTING} variable required by PostHog is missing or un-configured, "
      + f"this causes events to be silently missed. This error stops appearing once {POSTHOG_TOKEN_SETTING} is configured"
    )
  return False
