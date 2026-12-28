"""The wait the ombud check's 429 names (src/lib/skatteverket/ombud-verify-retry.ts; the page's half, which decides whether to ask
again by itself, is the web's)."""

import math
from datetime import datetime


def ombud_verify_retry_after_seconds(last_checked_at: datetime | None, now: datetime, interval_seconds: int) -> int:
  """Whole seconds until the next check is allowed: at least 1, at most the interval, which is also the wait when no check is
  recorded."""
  full = max(1, interval_seconds)
  if last_checked_at is None:
    return full
  left = math.ceil(last_checked_at.timestamp() + interval_seconds - now.timestamp())
  return min(full, max(1, left))
