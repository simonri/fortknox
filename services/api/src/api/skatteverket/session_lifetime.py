"""How long a personal Skatteverket (BankID) session can be used (src/lib/skatteverket/session-lifetime.ts)."""

from datetime import UTC, datetime

SKV_ACCESS_TOKEN_LIFETIME_MS = 60 * 60 * 1000
"""Access-token lifetime Skatteverket grants in the per flow."""

SKV_REFRESH_TOKEN_LIFETIME_MS = 65 * 60 * 1000
"""Refresh-token lifetime Skatteverket grants in the per flow."""

SKV_REFRESH_TOKEN_OBSERVED_LIFETIME_MS = 2 * 60 * 60 * 1000
"""The longest a refresh token has ever been seen working, above the documented 65 minutes."""

SKV_REFRESH_WINDOW_AFTER_EXPIRY_MS = SKV_REFRESH_TOKEN_LIFETIME_MS - SKV_ACCESS_TOKEN_LIFETIME_MS
"""How long after the access token's expiry a refresh still works."""

SKV_MAX_REFRESH_COUNT = 10
"""Maximum refreshes Skatteverket allows per BankID consent."""


def is_skv_session_refreshable(*, expires_at: datetime | None, has_refresh_token: bool, refresh_count: int | None, now: datetime | None = None) -> bool:
  """Whether a call on this stored session can still get a token without a new BankID login."""
  if not has_refresh_token or (refresh_count or 0) >= SKV_MAX_REFRESH_COUNT or expires_at is None:
    return False
  return ((now or datetime.now(UTC)) - expires_at).total_seconds() * 1000 < SKV_REFRESH_WINDOW_AFTER_EXPIRY_MS
