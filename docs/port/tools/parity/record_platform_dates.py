"""Re-record the platform.delta.04 parity fixtures of src/lib/dates/iso.ts at the f55bc8614 pin: the Swedish-day and
wall-clock helpers and the month arithmetic, over V8's Date edge cases (Date.UTC's 19xx years, Number() parts, the
24:00 hour, out-of-range offsets, clock-change days, years Intl prints without padding).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_dates.py        # writes the *.expected.json.gz files

| Fixture                                          | TS                                       | Python                                       |
| ------------------------------------------------ | ---------------------------------------- | -------------------------------------------- |
| platform/add_months_iso.expected.json.gz         | src/lib/dates/iso.ts#addMonthsIso        | api.common.dates.add_months_iso              |
| platform/bank_booking_day.expected.json.gz       | src/lib/dates/iso.ts#bankBookingDay      | api.common.dates.bank_booking_day            |
| platform/today_iso_stockholm.expected.json.gz    | src/lib/dates/iso.ts#todayIsoStockholm   | api.common.dates.today_iso_stockholm         |
| platform/stockholm_wall_time.expected.json.gz    | src/lib/dates/iso.ts#stockholmWallTimeToUtc | api.common.dates.stockholm_wall_time_to_utc |
| platform/end_of_day_stockholm.expected.json.gz   | src/lib/dates/iso.ts#endOfDayIsoStockholm | api.common.dates.end_of_day_iso_stockholm   |
| platform/previous_month_end.expected.json.gz     | src/lib/dates/iso.ts#previousMonthEndIso | api.common.dates.previous_month_end_iso      |

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_platform_mail import PLATFORM, iso_days, record  # noqa: E402

SEED = 20261207


def month_cases(rng: random.Random, n: int) -> list[list[object]]:
  bases = ["2026-03-31", "2028-02-29", "2026-01-16", "2026-11-30", "2026-07-02", "0050-01-31", "0099-12-31", "0100-03-31"]
  bases += ["-2026-01-05", "2026-01", "2026", "", "2026-1-5", "2026-01-05-07", " 2026-01-05", "2026-0x1-05", "2026-01-5.5"]
  bases += ["2026-13-01", "2026-00-31", "2026-01-00", "2026-01-99", "+275760-09-13", "275760-09-13", "1e3-01-01", "Infinity-01-01"]
  out: list[list[object]] = [[b, k] for b in bases for k in (-1, 0, 1, 12, -12, -1200)]
  out += [["2026-01-31", 0.5], ["2026-01-31", -0.5], ["2026-06-15", 1e7], ["2026-06-15", -3_300_000], ["2026-06-15", 3_300_000]]
  days = iso_days(rng, n)
  while len(out) < n:
    out.append([rng.choice(days), rng.randint(-40, 40)])
  return out


def booking_values(rng: random.Random, n: int) -> list[object]:
  out: list[object] = [None, "", " ", "2026-09-01", " 2026-08-31 ", "2026-01-05+01:00", "2026-01-05Z", "2026-09-01T00:01:00"]
  out += ["2026-09-01 00:01", "2026-08-31T22:01:00Z", "2026-08-31T22:01:00.000+00:00", "2026-09-01T00:01:00+02:00"]
  out += ["2026-08-31T23:01:00+0100", "2026-08-31T22:01+00", "2026-08-31t22:01:00z", "2026-08-31T22:01:00 Z", "2026-08-31T22:01:00 +01"]
  out += ["2026-08-31T22:01:00,5Z", "2026-08-31T24:00:00Z", "2026-08-31T24:00Z", "2026-08-31T24:01:00Z", "2026-08-31T25:00:00Z"]
  out += ["2026-08-31T23:60:00Z", "2026-08-31T23:59:60Z", "2026-08-31T22:00:00+24:00", "2026-08-31T22:00:00+23:59", "2026-08-31T22:00:00-23:59"]
  out += ["2026-08-31T22:00:00+01:60", "2026-08-31T22:00:00+1", "2026-08-31T22:00:00+01:0", "2026-08-31T22:00:00+01:00:00", "2026-08-31X22:00Z"]
  out += ["31/08/2026", "2026-02-31", "2026-02-29T10:00Z", "2028-02-29T23:30:00Z", "0000-01-01T00:00:00Z", "0000-01-01T00:00:00+01:00"]
  out += ["0005-06-01T22:30:00Z", "0999-12-31T23:30:00Z", "1878-12-31T23:10:00Z", "1879-01-01T00:00:00Z", "9999-12-31T23:30:00Z"]
  out += ["2026-03-29T00:59:59Z", "2026-03-29T01:00:00Z", "2026-10-25T00:59:59Z", "2026-10-25T01:00:00Z", "…2026-01-05", "2026-01-05 "]
  out += ["﻿2026-01-05T23:30Z", "2026-01-05T23:30Z﻿", "１２３４-01-01", "2026-01-05T23:30:00.123456789-05:30"]
  while len(out) < n:
    day = (datetime(1970, 1, 1) + timedelta(days=rng.randint(-200 * 365, 200 * 365))).strftime("%Y-%m-%d")
    hh, mm, ss = rng.randint(0, 24), rng.randint(0, 60), rng.randint(0, 60)
    sep = rng.choice("T T t")
    secs = rng.choice(["", f":{ss:02d}", f":{ss:02d}.{rng.randint(0, 999)}"])
    zone = rng.choice(["", "Z", "z", f"+{rng.randint(0, 24):02d}", f"-{rng.randint(0, 24):02d}:{rng.randint(0, 60):02d}", f"+{rng.randint(0, 14):02d}{rng.randint(0, 59):02d}"])
    pad = rng.choice(["", "", " ", "  "])
    out.append(f"{pad}{day}{sep}{hh:02d}:{mm:02d}{secs}{rng.choice(['', ' '])}{zone}{pad}")
  return out


def instants(rng: random.Random, n: int) -> list[str]:
  out = ["2026-06-30T22:30:00.000Z", "2026-01-15T22:30:00.000Z", "2026-01-15T23:30:00.000Z", "2026-12-31T23:30:00.000Z"]
  out += ["2026-03-29T00:59:59.999Z", "2026-03-29T01:00:00.000Z", "2026-10-25T00:59:59.999Z", "2026-10-25T01:00:00.000Z"]
  out += ["0005-06-01T22:30:00.000Z", "0999-12-31T23:30:00.000Z", "1878-12-31T23:10:00.000Z", "1900-01-01T00:00:00.000Z"]
  out += ["1940-05-14T22:30:00.000Z", "1980-04-06T00:30:00.000Z", "9999-12-31T22:59:59.999Z"]
  start = datetime(1850, 1, 1, tzinfo=UTC)
  while len(out) < n:
    at = start + timedelta(milliseconds=rng.randint(0, 250 * 365 * 86_400_000))
    out.append(at.isoformat(timespec="milliseconds").replace("+00:00", "Z"))
  return out


def wall_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [["2027-02-12", "09:00"], ["2027-06-30", "09:00"], ["2027-02-12", "14:30:00"], ["2027-03-28", "09:00"]]
  out += [["2027-10-31", "09:00"], ["2027-03-28", "02:30"], ["2027-03-28", "03:00"], ["2027-10-31", "02:30"], ["2027-10-31", "03:00"]]
  out += [["2027-03-28", "01:59"], ["2027-10-31", "01:59"], ["2027-01-01", "00:00"], ["2026-12-31", "24:00"], ["2026-12-31", "23:60"]]
  out += [["2027-01-01", "9"], ["2027-01-01", ""], ["2027-01-01", "aa:bb"], ["2027-1-1", "09:00"], ["0050-06-01", "09:00"], ["1960-06-01", "12:00"]]
  out += [["2027-01-01", " 09 : 30 "], ["2027-01-01", "0x10:00"], ["garbage", "09:00"], ["2027-02-31", "09:00"], ["2027-13-01", "09:00"]]
  while len(out) < n:
    day = (datetime(1990, 1, 1) + timedelta(days=rng.randint(0, 60 * 365))).strftime("%Y-%m-%d")
    out.append([day, f"{rng.randint(0, 23):02d}:{rng.choice([0, 15, 30, 45, rng.randint(0, 59)]):02d}"])
  return out


def main() -> None:
  rng = random.Random(SEED)
  days = iso_days(rng, 1_500)
  with TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/dates/iso.ts", "addMonthsIso", month_cases(rng, 2_000), PLATFORM / "add_months_iso.expected.json.gz", t)
    record("src/lib/dates/iso.ts", "bankBookingDay", [[v] for v in booking_values(rng, 3_000)], PLATFORM / "bank_booking_day.expected.json.gz", t)
    record("src/lib/dates/iso.ts", "todayIsoStockholm", [[{"$date": i}] for i in instants(rng, 2_000)], PLATFORM / "today_iso_stockholm.expected.json.gz", t)
    record("src/lib/dates/iso.ts", "stockholmWallTimeToUtc", wall_cases(rng, 2_000), PLATFORM / "stockholm_wall_time.expected.json.gz", t)
    record("src/lib/dates/iso.ts", "endOfDayIsoStockholm", [[d] for d in days], PLATFORM / "end_of_day_stockholm.expected.json.gz", t)
    record("src/lib/dates/iso.ts", "previousMonthEndIso", [[d] for d in days], PLATFORM / "previous_month_end.expected.json.gz", t)


if __name__ == "__main__":
  main()
