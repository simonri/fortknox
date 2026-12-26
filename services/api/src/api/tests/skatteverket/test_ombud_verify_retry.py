"""The server half of src/lib/skatteverket/__tests__/ombud-verify-retry.test.ts; the page's half is
apps/web/src/lib/skatteverket/ombud-verify-retry.test.ts."""

from datetime import UTC, datetime, timedelta

from api.skatteverket.ombud_verify_retry import ombud_verify_retry_after_seconds

NOW = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)


def _wait(ago_ms: int) -> int:
  return ombud_verify_retry_after_seconds(NOW - timedelta(milliseconds=ago_ms), NOW, 60)


class TestOmbudVerifyRetryAfterSeconds:
  def test_is_what_is_left_of_the_minute_in_whole_seconds_rounded_up(self) -> None:
    assert _wait(20_000) == 40
    assert _wait(20_500) == 40
    assert _wait(59_900) == 1

  def test_is_never_under_a_second_and_never_over_the_interval(self) -> None:
    assert _wait(60_000) == 1
    assert _wait(90_000) == 1
    assert _wait(-30_000) == 60

  def test_is_the_full_interval_when_no_check_is_recorded(self) -> None:
    assert ombud_verify_retry_after_seconds(None, NOW, 60) == 60
