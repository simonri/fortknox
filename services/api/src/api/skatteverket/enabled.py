"""src/lib/skatteverket/enabled.ts."""

from api.settings import settings


def is_skatteverket_enabled() -> bool:
  return settings.SKATTEVERKET_ENABLED == "true"
