"""Port of src/lib/skatteverket/__tests__/session-lifetime.test.ts. An expiry is an aware datetime or None here (the token row's
column), so the TS's epoch, ISO string, Date and unparsable forms are one."""

from datetime import UTC, datetime, timedelta

import pytest
from api.skatteverket.session_lifetime import SKV_MAX_REFRESH_COUNT, SKV_REFRESH_WINDOW_AFTER_EXPIRY_MS, is_skv_session_refreshable

T0 = datetime(2026, 9, 1, 9, 32, 6, tzinfo=UTC)
EXPIRES = T0 + timedelta(hours=1)
WINDOW = timedelta(milliseconds=SKV_REFRESH_WINDOW_AFTER_EXPIRY_MS)


def refreshable(now: datetime, *, expires_at: datetime | None = EXPIRES, has_refresh_token: bool = True, refresh_count: int = 0) -> bool:
  return is_skv_session_refreshable(expires_at=expires_at, has_refresh_token=has_refresh_token, refresh_count=refresh_count, now=now)


def test_the_window_is_five_minutes() -> None:
  assert WINDOW == timedelta(minutes=5)


@pytest.mark.parametrize(
  ("now", "expected"),
  [
    pytest.param(T0 + timedelta(minutes=30), True, id="the access token is still valid"),
    pytest.param(EXPIRES + WINDOW - timedelta(milliseconds=1), True, id="within five minutes of its expiry"),
    pytest.param(EXPIRES + WINDOW, False, id="the 65-minute refresh token has died"),
    pytest.param(EXPIRES + timedelta(days=1), False, id="back the next day"),
  ],
)
def test_refreshable_until_the_refresh_token_dies(now: datetime, expected: bool) -> None:
  assert refreshable(now) is expected


def test_not_without_a_refresh_token() -> None:
  assert not refreshable(T0, has_refresh_token=False)


def test_not_at_the_refresh_cap() -> None:
  assert not refreshable(T0, refresh_count=SKV_MAX_REFRESH_COUNT)
  assert refreshable(T0, refresh_count=SKV_MAX_REFRESH_COUNT - 1)


def test_not_without_an_expiry() -> None:
  assert not refreshable(T0, expires_at=None)
