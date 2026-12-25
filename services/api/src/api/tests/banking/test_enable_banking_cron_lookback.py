"""Port of src/extensions/general/enable-banking/lib/__tests__/cron-lookback.test.ts (11 cases): incrementalLookbackDays
and cronLookbackDays (api.open_banking.cron_plan incremental_lookback_days and cron_lookback_days; the first ported early by banking.api.01)."""

from datetime import UTC, date, datetime

from api.open_banking.cron_plan import cron_lookback_days, incremental_lookback_days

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


class TestCronLookbackDays:
  def test_takes_the_90_day_first_import_while_it_is_still_owed_and_no_date_was_saved(self) -> None:
    # Whatever the last manual sync.
    assert cron_lookback_days({"initial_sync_completed_at": None, "last_synced_at": days_ago(1)}, NOW) == 90
    assert cron_lookback_days({"last_synced_at": None}, NOW) == 90

  def test_starts_the_owed_first_import_at_the_date_saved_with_the_account_selection(self) -> None:
    # NOW is 2026-09-02T05:00Z: a saved 2026-08-03 is 30 whole days back, so the cron's from date is 2026-08-03 again.
    assert cron_lookback_days({"initial_sync_completed_at": None, "initial_sync_requested_from": "2026-08-03"}, NOW) == 30
    # The column is a date.
    assert cron_lookback_days({"initial_sync_completed_at": None, "initial_sync_requested_from": date(2026, 8, 3)}, NOW) == 30
    # A year's history the user picked is not cut to the 90 days.
    assert cron_lookback_days({"initial_sync_completed_at": None, "initial_sync_requested_from": "2025-09-02"}, NOW) == 365
    # A date saved today still fetches a day.
    assert cron_lookback_days({"initial_sync_completed_at": None, "initial_sync_requested_from": "2026-09-02"}, NOW) == 1

  def test_keeps_90_days_for_a_first_import_without_a_usable_saved_date(self) -> None:
    assert cron_lookback_days({"initial_sync_completed_at": None, "initial_sync_requested_from": None}, NOW) == 90
    assert cron_lookback_days({"initial_sync_completed_at": None, "initial_sync_requested_from": "soon"}, NOW) == 90

  def test_ignores_the_saved_date_once_the_first_import_is_done(self) -> None:
    connection = {"initial_sync_completed_at": days_ago(30), "initial_sync_requested_from": "2025-09-02", "last_synced_at": days_ago(1)}
    assert cron_lookback_days(connection, NOW) == 7

  def test_takes_the_incremental_window_once_the_first_import_is_done(self) -> None:
    assert cron_lookback_days({"initial_sync_completed_at": days_ago(30), "last_synced_at": days_ago(1)}, NOW) == 7
    assert cron_lookback_days({"initial_sync_completed_at": days_ago(30), "last_synced_at": days_ago(20)}, NOW) == 21
