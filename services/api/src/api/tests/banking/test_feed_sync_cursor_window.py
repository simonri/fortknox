"""Port of src/lib/feed-sync/__tests__/cursor-window.test.ts (13 cases): connectionStartMs, resolveWindowStartMs,
isBeforeFirstAdvance, parseBackfillFrom and backfillDateErrorMessage (api.transactions.feed_sync)."""

import re
from dataclasses import replace
from datetime import UTC, datetime

from api.auth.dates import js_date_parse
from api.transactions.feed_sync import (
  CursorWindowConnection,
  _shift_utc_years,
  backfill_date_error_message,
  connection_start_ms,
  is_before_first_advance,
  parse_backfill_from,
  resolve_window_start_ms,
)

CONNECTED_AT = "2026-09-09T10:00:00.000Z"
CREATED_AT = "2026-09-09T09:59:00.000Z"
OVERLAP_MS = 24 * 60 * 60 * 1000


def connection(**overrides: str | None) -> CursorWindowConnection:
  return replace(CursorWindowConnection(cursor=CONNECTED_AT, connected_at=CONNECTED_AT, created_at=CREATED_AT), **overrides)


def iso(ms: float) -> str:
  """`new Date(ms).toISOString()`."""
  return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms) % 1000:03d}Z"


def parse(value: str) -> float:
  ms = js_date_parse(value)
  assert ms is not None
  return ms


class TestConnectionStartMs:
  def test_prefers_connected_at_then_created_at_then_now(self) -> None:
    assert iso(connection_start_ms(connection())) == CONNECTED_AT
    assert iso(connection_start_ms(connection(connected_at=None))) == CREATED_AT
    now = parse("2026-09-20T00:00:00.000Z")
    assert connection_start_ms(CursorWindowConnection(connected_at=None, created_at=None), now) == now
    assert connection_start_ms(CursorWindowConnection(connected_at="not a date", created_at=None), now) == now


class TestResolveWindowStartMs:
  def test_starts_the_first_sync_at_the_connection_moment_not_a_day_earlier(self) -> None:
    # The activation path seeds the cursor with connected_at; the overlap must not drag the window back into sales
    # the user booked from the bank.
    assert iso(resolve_window_start_ms(connection(), OVERLAP_MS)) == CONNECTED_AT

  def test_keeps_the_overlap_once_the_cursor_has_moved_past_the_connection(self) -> None:
    start = resolve_window_start_ms(connection(cursor="2026-09-20T10:00:00.000Z"), OVERLAP_MS)
    assert iso(start) == "2026-09-19T10:00:00.000Z"

  def test_clamps_the_overlap_at_the_connection_moment_while_still_within_a_day_of_it(self) -> None:
    start = resolve_window_start_ms(connection(cursor="2026-09-09T18:00:00.000Z"), OVERLAP_MS)
    assert iso(start) == CONNECTED_AT

  def test_falls_back_to_the_connections_own_start_when_the_cursor_is_null_or_unreadable(self) -> None:
    assert iso(resolve_window_start_ms(connection(cursor=None), OVERLAP_MS)) == CONNECTED_AT
    assert iso(resolve_window_start_ms(connection(cursor=None, connected_at=None), OVERLAP_MS)) == CREATED_AT
    assert iso(resolve_window_start_ms(connection(cursor="garbage"), OVERLAP_MS)) == CONNECTED_AT

  def test_honours_an_explicit_backfill_cursor_exactly_without_reaching_a_day_further_back(self) -> None:
    start = resolve_window_start_ms(connection(cursor="2026-01-01T00:00:00.000Z"), OVERLAP_MS)
    assert iso(start) == "2026-01-01T00:00:00.000Z"


class TestIsBeforeFirstAdvance:
  def test_is_true_until_the_cursor_has_passed_the_connection_moment(self) -> None:
    assert is_before_first_advance(connection(cursor=None)) is True
    assert is_before_first_advance(connection()) is True
    assert is_before_first_advance(connection(cursor="2026-01-01T00:00:00.000Z")) is True
    assert is_before_first_advance(connection(cursor="2026-09-09T10:00:01.000Z")) is False


NOW = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)


class TestParseBackfillFrom:
  def test_accepts_a_plain_date_and_pins_it_to_midnight_utc(self) -> None:
    assert parse_backfill_from("2026-01-01", 3, NOW) == {"iso": "2026-01-01T00:00:00.000Z"}

  def test_rejects_anything_that_is_not_a_yyyy_mm_dd_string(self) -> None:
    assert parse_backfill_from(None, 3, NOW) == {"error": "invalid"}
    assert parse_backfill_from("2026-1-1", 3, NOW) == {"error": "invalid"}
    assert parse_backfill_from(20260101, 3, NOW) == {"error": "invalid"}

  def test_rejects_a_day_that_does_not_exist_instead_of_rolling_it_over(self) -> None:
    # Date.parse turns 2026-02-31T00:00:00Z into 3 March.
    assert parse_backfill_from("2026-02-31", 3, NOW) == {"error": "invalid"}

  def test_rejects_a_future_start_date(self) -> None:
    assert parse_backfill_from("2026-09-15", 3, NOW) == {"error": "future"}

  def test_caps_how_far_back_a_backfill_may_reach(self) -> None:
    floor = _shift_utc_years(NOW.timestamp() * 1000, 3)
    just_inside = iso(floor + 86_400_000)[:10]
    too_old = iso(floor - 2 * 86_400_000)[:10]
    assert "iso" in parse_backfill_from(just_inside, 3, NOW)
    assert parse_backfill_from(too_old, 3, NOW) == {"error": "too_old"}
    assert "iso" in parse_backfill_from(too_old, 5, NOW)

  def test_floor_of_a_29_february_rolls_over_to_1_march(self) -> None:
    """setUTCFullYear on 29 February into a non-leap year lands on 1 March (not in the TS file; pins the port)."""
    leap = datetime(2028, 2, 29, 12, tzinfo=UTC).timestamp() * 1000
    assert iso(_shift_utc_years(leap, 3)) == "2025-03-01T12:00:00.000Z"


class TestBackfillDateErrorMessage:
  def test_names_the_cap_in_the_too_old_sentence(self) -> None:
    assert "3 år" in backfill_date_error_message("too_old", 3)
    assert re.search("startdatum", backfill_date_error_message("invalid", 3))
    assert re.search("framtiden", backfill_date_error_message("future", 3))
