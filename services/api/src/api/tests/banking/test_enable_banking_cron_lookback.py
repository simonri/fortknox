"""Port of src/extensions/general/enable-banking/lib/__tests__/cron-lookback.test.ts (6 cases): incrementalLookbackDays
(api.open_banking.cron_plan.incremental_lookback_days, ported early by banking.api.01)."""

from datetime import UTC, datetime

from api.open_banking.cron_plan import incremental_lookback_days

NOW = datetime(2026, 9, 2, 5, tzinfo=UTC).timestamp() * 1000


def days_ago(d: float) -> str:
  return datetime.fromtimestamp((NOW - d * 24 * 60 * 60 * 1000) / 1000, tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TestIncrementalLookbackDays:
  def test_keeps_the_7_day_window_when_the_last_sync_is_recent(self) -> None:
    assert incremental_lookback_days(days_ago(0), NOW) == 7
    assert incremental_lookback_days(days_ago(1), NOW) == 7
    assert incremental_lookback_days(days_ago(5), NOW) == 7

  def test_widens_the_window_to_cover_a_gap_with_one_day_of_overlap(self) -> None:
    assert incremental_lookback_days(days_ago(7), NOW) == 8
    assert incremental_lookback_days(days_ago(20), NOW) == 21

  def test_rounds_a_partial_day_up_so_the_gap_is_never_under_covered(self) -> None:
    assert incremental_lookback_days(days_ago(10.4), NOW) == 12

  def test_caps_at_the_90_day_psd2_limit(self) -> None:
    assert incremental_lookback_days(days_ago(200), NOW) == 90
    assert incremental_lookback_days(days_ago(89), NOW) == 90

  def test_falls_back_to_7_days_when_there_is_no_usable_timestamp(self) -> None:
    assert incremental_lookback_days(None, NOW) == 7
    # `undefined` is None here too.
    assert incremental_lookback_days(None, NOW) == 7
    assert incremental_lookback_days("not a date", NOW) == 7

  def test_never_goes_below_7_days_for_a_future_timestamp_clock_skew(self) -> None:
    assert incremental_lookback_days(days_ago(-2), NOW) == 7
