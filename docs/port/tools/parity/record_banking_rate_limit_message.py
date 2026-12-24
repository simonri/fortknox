"""Re-record the rate-limit message parity fixtures from Accounted (PLAN §6.2, a user-visible format output).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_rate_limit_message.py     # writes rate_limit_messages / retry_after_seconds

Covers src/extensions/general/enable-banking/lib/rate-limit-message.ts (since f55bc8614 a re-export of
src/lib/bank-sync/sync-hold-message.ts), ported to api/transactions/sync_hold_message.py:
rateLimitMessages(until, now), the Swedish and English 429 BANK_RATE_LIMITED
text whose time Node's ICU formats in Europe/Stockholm ('13:00' the same Stockholm day, '21 sep. 08:00' / '21 Sept
08:00' otherwise), over every month in sv-SE and en-GB (so 'maj', 'juni', 'mars', 'Sept' and the dotted
abbreviations), same-day and other-day cooldowns, both DST switches, the minutes either side of Stockholm midnight,
local 00:xx (an ICU that printed '24:00' would show here), the year rollover, :59.999 (worded as the next whole minute) and seeded random
pairs; and retryAfterSeconds over seeded and edge differences (fractions, zero, negative). The inputs are seeded, so a
re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
MODULE = "src/extensions/general/enable-banking/lib/rate-limit-message.ts"
SEED = 20261117
HOUR = 60 * 60 * 1000


def _ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0, ms: int = 0) -> int:
  return int(datetime(year, month, day, hour, minute, second, ms * 1000, tzinfo=UTC).timestamp() * 1000)


def _message_cases(rng: random.Random) -> list[list[int]]:
  cases: list[list[int]] = []
  # Every month, two years: the same Stockholm day, the next day, a few days on.
  for year in (2026, 2027):
    for month in range(1, 13):
      now = _ms(year, month, 15, 10)
      for delta in (60_000, HOUR, 5 * HOUR, 20 * HOUR, 3 * 24 * HOUR, 6 * HOUR + 1):
        cases.append([now + delta, now])
      cases.append([_ms(year, month, 1, 6, 5), _ms(year, month, 1, 5)])
      cases.append([_ms(year, month, 28, 12), _ms(year, month, 27, 12)])
  # Both DST switches (Europe/Stockholm: 2026-03-29 and 2026-10-25 at 01:00 UTC), minute by minute through the hour.
  for day in ((2026, 3, 29), (2026, 10, 25), (2027, 3, 28), (2027, 10, 31)):
    for minutes in range(-120, 181, 15):
      at = _ms(*day, 1) + minutes * 60_000
      cases.append([at, at - 30 * 60_000])
      cases.append([at, at - 3 * HOUR])
      cases.append([at + 6 * HOUR, at])
  # Either side of Stockholm midnight, winter (UTC+1) and summer (UTC+2): local 00:xx included.
  for base in (_ms(2026, 1, 20), _ms(2026, 7, 20)):
    for minutes in range(-180, 121, 10):
      until = base + minutes * 60_000
      for back in (1, 30 * 60_000, 2 * HOUR, 5 * HOUR):
        cases.append([until, until - back])
  # The year rollover, and the last millisecond of a minute (worded as the next whole minute).
  cases.append([_ms(2027, 1, 1, 0, 30), _ms(2026, 12, 31, 20)])
  cases.append([_ms(2026, 12, 31, 22, 59, 59, 999), _ms(2026, 12, 31, 22)])
  cases.append([_ms(2026, 12, 31, 23, 0, 0, 1), _ms(2026, 12, 31, 22)])
  cases.append([_ms(2026, 9, 20, 10, 59, 59, 999), _ms(2026, 9, 20, 10)])
  cases.append([_ms(2026, 9, 20, 11), _ms(2026, 9, 20, 10)])  # the TS test's NOW + 1 h
  cases.append([_ms(2026, 9, 21, 6), _ms(2026, 9, 20, 10)])  # the TS test's NOW + 20 h
  # Seeded pairs across 2026-2028: a cooldown of up to six hours, sometimes days.
  start = datetime(2026, 1, 1, tzinfo=UTC)
  for _ in range(600):
    now = int((start + timedelta(seconds=rng.randrange(3 * 366 * 24 * 3600))).timestamp() * 1000) + rng.randrange(1000)
    delta = rng.choice((rng.randrange(1, 6 * HOUR + 1), rng.randrange(1, 7 * 24 * HOUR), HOUR, 6 * HOUR))
    cases.append([now + delta, now])
  return cases


def _retry_cases(rng: random.Random) -> list[list[float]]:
  now = _ms(2026, 9, 20, 10)
  cases: list[list[float]] = [[now + d, now] for d in (1500, -5000, 0, 1, 999, 1000, 1001, 2000, HOUR, 6 * HOUR, -1, 0.5, 999.5, 1000.25)]
  for _ in range(300):
    cases.append([now + rng.randrange(-10_000, 7 * 24 * HOUR), now])
  return cases


def _record(export: str, cases: list[list[float]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f)
  subprocess.run(["node", str(RUN), MODULE, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  _record("rateLimitMessages", _message_cases(rng), "rate_limit_messages.expected.json.gz")
  _record("retryAfterSeconds", _retry_cases(rng), "retry_after_seconds.expected.json.gz")


if __name__ == "__main__":
  main()
