"""Sync-window arithmetic shared by the cursor-based connector feeds (Shopify, WooCommerce, Stripe): port of
src/lib/feed-sync/cursor-window.ts. Zettle carries the same logic inline since PR #2619; this module is that logic
lifted out so the other three do not each grow a private copy.

The cursor IS the start date. Everything before it was either already imported or settled before the merchant
connected, in which case it is already booked from the bank side. The activation path of each connector writes the
connection moment into the cursor, so a first sync starts there instead of importing history the user already
handled (issues #2570, #2631).

The overlap only exists to re-read rows that landed slightly out of order behind the cursor, so it must never reach
past the point the connection is responsible for: the connection moment, or an explicitly chosen backfill date when
that is earlier. Clamping on min(cursor, connection start) covers both without a second column.

Times are epoch milliseconds, as the TS's `Date.parse` / `Date.now()` numbers.
"""

import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from api.auth.dates import js_date_parse
from api.common.invariants.iso_date import is_iso_date_shaped

DAY_MS = 86_400_000


@dataclass(frozen=True, slots=True)
class CursorWindowConnection:
  """A connector row's sync position: `cursor` (ISO, everything before it is handled), `connected_at` (when the
  connection went active) and `created_at` (the row's creation, the fallback when connected_at is missing)."""

  cursor: str | None = None
  connected_at: str | None = None
  created_at: str | None = None


def _now_ms() -> float:
  return float(math.floor(time.time() * 1000))


def _parse(value: str | None) -> float | None:
  """`Date.parse(value)`, None for NaN (and for a missing value)."""
  if not value:
    return None
  ms = js_date_parse(value)
  return ms if ms is not None and math.isfinite(ms) else None


def connection_start_ms(connection: CursorWindowConnection, now: float | None = None) -> float:
  """The moment this connection became responsible for the account's history."""
  raw = connection.connected_at if connection.connected_at is not None else connection.created_at
  ms = _parse(raw)
  if ms is not None:
    return ms
  return _now_ms() if now is None else now


def resolve_window_start_ms(connection: CursorWindowConnection, overlap_ms: float, now: float | None = None) -> float:
  """Start of the next fetch window (epoch ms).

  A connection with no cursor (connected before the cursor was seeded, or a legacy row) falls back to its own
  connection moment, never to a fixed number of days."""
  start_ms = connection_start_ms(connection, now)
  if not connection.cursor:
    return start_ms
  cursor_ms = _parse(connection.cursor)
  if cursor_ms is None:
    return start_ms
  floor_ms = max(0.0, min(cursor_ms, start_ms))
  return max(cursor_ms - overlap_ms, floor_ms)


def is_before_first_advance(connection: CursorWindowConnection, now: float | None = None) -> bool:
  """Whether nothing past the connection moment has been processed yet: the cursor is missing or still at (or
  behind) the connection start. Connectors that do one-time setup on their first real run (Stripe seeds 1686 into
  the chart) key on this instead of on a null cursor, which no longer happens for a freshly activated connection."""
  if not connection.cursor:
    return True
  cursor_ms = _parse(connection.cursor)
  if cursor_ms is None:
    return True
  return cursor_ms <= connection_start_ms(connection, now)


type BackfillDateError = Literal["invalid", "future", "too_old"]
"""Why a user-chosen backfill start date was refused."""


def _days_from_civil(y: int, m: int, d: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date (any year, as JS Date counts them)."""
  y -= m <= 2
  era = (y if y >= 0 else y - 399) // 400
  yoe = y - era * 400
  doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468


def _is_leap(y: int) -> bool:
  return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


def _days_in_month(y: int, m: int) -> int:
  return [31, 29 if _is_leap(y) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]


def _ms_of(now: datetime | float | None) -> float:
  if now is None:
    return _now_ms()
  if isinstance(now, datetime):
    return float(math.floor(now.timestamp() * 1000))
  return float(now)


def _shift_utc_years(ms: float, years: int) -> float:
  """`d.setUTCFullYear(d.getUTCFullYear() - years)` on the date `ms`: same month, day and time of day, a 29 February
  that does not exist in the target year rolling over to 1 March."""
  days, time_of_day = divmod(int(ms), DAY_MS)
  # civil_from_days
  z = days + 719468
  era = (z if z >= 0 else z - 146096) // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  y = yoe + era * 400
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  d = doy - (153 * mp + 2) // 5 + 1
  m = mp + (3 if mp < 10 else -9)
  y += m <= 2
  target = y - years
  extra = 0
  if d > _days_in_month(target, m):
    extra = d - _days_in_month(target, m)
    d = _days_in_month(target, m)
  return float((_days_from_civil(target, m, d) + extra) * DAY_MS + time_of_day)


def parse_backfill_from(value: object, max_years: int, now: datetime | float | None = None) -> dict[str, str]:
  """Validate a user-chosen backfill start ('YYYY-MM-DD') into a cursor value pinned to midnight UTC: `{"iso": ...}`
  or `{"error": BackfillDateError}`. Date.parse rolls a nonexistent day over ('2026-02-31' becomes 3 March), so the
  TS compares the parsed value back against the input; a nonexistent day is refused here the same way.

  `max_years` is how far back the connector allows a backfill to reach; a mistyped year must not turn into an
  unbounded scan."""
  if not isinstance(value, str) or not is_iso_date_shaped(value):
    return {"error": "invalid"}
  y, m, d = int(value[0:4]), int(value[5:7]), int(value[8:10])
  if not (1 <= m <= 12) or not (1 <= d <= _days_in_month(y, m)):
    return {"error": "invalid"}
  ms = float(_days_from_civil(y, m, d) * DAY_MS)
  now_ms = _ms_of(now)
  if ms > now_ms:
    return {"error": "future"}
  floor = _shift_utc_years(now_ms, max_years)
  if ms < floor:
    return {"error": "too_old"}
  return {"iso": f"{value}T00:00:00.000Z"}


def backfill_date_error_message(error: BackfillDateError, max_years: int) -> str:
  """User-facing (Swedish) sentence for a refused backfill date."""
  match error:
    case "invalid":
      return "Ange ett giltigt startdatum (ÅÅÅÅ-MM-DD)."
    case "future":
      return "Startdatumet kan inte ligga i framtiden."
    case "too_old":
      return f"Startdatumet kan vara högst {max_years} år tillbaka."
