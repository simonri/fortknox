"""Port of src/extensions/general/skatteverket/__tests__/cron-error-slot.test.ts."""

from datetime import datetime

import pytest
from api.skatteverket.cron_error_slot import CRON_ERROR_WINDOW_MS, cron_run_raises_errors

MINUTE = 60 * 1000


@pytest.mark.parametrize(
  ("first", "interval", "raising"),
  [
    pytest.param("00:00:02", 15 * MINUTE, ["00:00", "06:00", "12:00", "18:00"], id="every 15 minutes: four of the day's 96 runs"),
    pytest.param("00:30:05", 120 * MINUTE, ["00:30", "06:30", "12:30", "18:30"], id="every two hours, half past"),
  ],
)
def test_raises_in_the_first_run_of_each_six_hour_utc_window_only(first: str, interval: int, raising: list[str]) -> None:
  started = round(datetime.fromisoformat(f"2026-11-13T{first}+00:00").timestamp() * 1000)
  midnight = round(datetime.fromisoformat("2026-11-14T00:00:00+00:00").timestamp() * 1000)
  runs = [run for run in range(started, midnight, interval) if cron_run_raises_errors(run, interval)]
  assert [f"{run // MINUTE // 60 % 24:02d}:{run // MINUTE % 60:02d}" for run in runs] == raising


def test_is_the_six_hour_window() -> None:
  assert CRON_ERROR_WINDOW_MS == 6 * 60 * MINUTE
