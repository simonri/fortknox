"""api.integrations.js_date: `new Date(string)` as V8 parses it.

Carried over from the validation.test.ts port when Accounted deleted validation.ts (integrations_core.delta.05): the
parser stays for its other callers (api.invoices).
"""

import os
import time
from collections.abc import Iterator
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from api.integrations.js_date import js_date_ms


@pytest.fixture
def stockholm() -> Iterator[None]:
  previous = os.environ.get("TZ")
  os.environ["TZ"] = "Europe/Stockholm"
  time.tzset()
  try:
    yield
  finally:
    if previous is None:
      del os.environ["TZ"]
    else:
      os.environ["TZ"] = previous
    time.tzset()


def _stockholm_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
  return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Europe/Stockholm")).timestamp() * 1000


# new Date(s).getTime() recorded from node 26, for inputs whose result does not depend on the server's time zone.
@pytest.mark.parametrize(
  ("text", "expected"),
  [
    ("20990101", None),
    ("20990101T100000", None),
    ("2099-01-01T10:00:00+02", None),
    ("2099-W01-1", None),
    ("275760-09-13T00:00:00.001Z", None),
    ("2099-01-01", 4070908800000),
    ("Mon, 01 Jan 2099 00:00:00 GMT", 4070908800000),
    ("1/2/2099 10:00 PM GMT+0200", 4071067200000),
    ("2099-01-01T24:00:00Z", 4070995200000),
    ("12/31/1999 23:59:59 UTC", 946684799000),
  ],
)
def test_js_date_ms_matches_v8(text: str, expected: int | None) -> None:
  assert js_date_ms(text) == expected


# The legacy forms are local time; a date-time ISO string without an offset is local time too, with the offset in
# force at that wall time (CEST in summer, CET after the October changeover).
@pytest.mark.usefixtures("stockholm")
@pytest.mark.parametrize(
  ("text", "expected"),
  [
    ("2099/01/01", _stockholm_ms(2099, 1, 1)),
    ("Jan 1 2099", _stockholm_ms(2099, 1, 1)),
    ("2099-1-1", _stockholm_ms(2099, 1, 1)),
    ("1/2/2020", _stockholm_ms(2020, 1, 2)),
    ("2026-07-01T12:00", _stockholm_ms(2026, 7, 1, 12)),
    ("2026-10-25T23:30", _stockholm_ms(2026, 10, 25, 23, 30)),
  ],
)
def test_local_time_forms_take_the_local_offset(text: str, expected: float) -> None:
  assert js_date_ms(text) == expected
