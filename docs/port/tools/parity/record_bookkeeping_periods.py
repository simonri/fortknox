"""Re-record the accrual-schedule and fiscal-period-duration parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_bookkeeping_periods.py     # writes the *.expected.json.gz files

Covers src/lib/bookkeeping/accruals/compute.ts (the öre split of a periodisering over its months, where
Math.round(total * 100) runs on a double, and the ISO month/day helpers) and
src/lib/bookkeeping/validate-period-duration.ts (BFL 3 kap. period shape). The inputs are seeded, so a re-record
against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

from record_money import edge_values, encode

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BOOKKEEPING = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
COMPUTE = "src/lib/bookkeeping/accruals/compute.ts"
DURATION = "src/lib/bookkeeping/validate-period-duration.ts"
SEED = 20261116


def _iso(y: int, m: int, d: int) -> str:
  return f"{y:04d}-{m:02d}-{d:02d}"


def amount_cases(rng: random.Random) -> list[list[object]]:
  """[totalAmount, months]: the money edges (ties, drift, sub-öre, huge, non-finite) over 1..18 months, random
  amounts, and invalid month counts."""
  cases: list[list[object]] = []
  for v in edge_values()[::7]:
    cases.append([v, rng.randint(1, 18)])
  for total in (0.01, 0.02, 0.11, 0.12, 0.13, 1.0, 100.0, 1000.0, 1200.0, 1234.56, 99999.99, 0.1 + 0.2, 1.005, 2.675, 10.075, 8.675, 19.99 * 3):
    for months in (1, 2, 3, 7, 11, 12, 13, 18, 24, 36):
      cases.append([total, months])
  for months in (0, -1, 1.5, 2.0000001):
    cases.append([1000.0, months])
  for _ in range(3000):
    kind = rng.randrange(3)
    if kind == 0:
      total = rng.randint(1, 10**9) / 100
    elif kind == 1:
      total = rng.randint(1, 10**8) / 1000
    else:
      total = sum(rng.randint(1, 10**6) / 100 for _ in range(rng.randint(2, 5)))
    cases.append([total, rng.randint(1, 60)])
  return cases


def date_strings(rng: random.Random) -> list[str]:
  """Real dates, month/year boundaries, out-of-range days and months (Date.UTC rolls them over), two-digit years
  (19xx), and strings Number() reads differently from int()."""
  out = ["2026-01-15", "2026-03-31", "2026-12-31", "2024-02-28", "2024-02-29", "2025-02-28", "2100-02-28", "2000-02-29", "1999-12-31"]
  out += ["2026-02-31", "2026-04-31", "2026-13-01", "2026-00-00", "2026-00-15", "2026-12-32", "2026-99-99", "0099-01-01", "0000-06-30", "0100-12-31"]
  out += ["9999-12-31", " 202-1 -1 ", "2026-1.-1.", "202.-06-15", "0_01-01-01", "2026-0x-01", "2026-1e-01", "abcd-ef-gh", "", "2026", "2026-06", "+202-06-15"]
  out += ["-001-06-15", "2026-06-15T10:00:00Z", "2026/06/15"]
  for _ in range(400):
    y = rng.choice((rng.randint(1990, 2040), rng.randint(0, 9999)))
    out.append(_iso(y, rng.randint(1, 12), rng.randint(1, 31)))
  return out


def month_pairs(rng: random.Random) -> list[list[object]]:
  pairs: list[list[object]] = [
    ["2026-01-01", "2026-12-31"],
    ["2026-01-15", "2026-01-20"],
    ["2026-11-01", "2027-02-28"],
    ["2026-03-01", "2026-02-28"],
    ["2026-01-01", "2026-01-01"],
    ["2025-07-01", "2026-12-31"],
    ["2026-13-01", "2027-01-01"],
    ["2026-00-01", "2026-01-01"],
    ["abcd-01-01", "2026-01-01"],
    ["-001-06-15", "0001-06-15"],
  ]
  for _ in range(500):
    y = rng.randint(1990, 2040)
    m = rng.randint(1, 12)
    y2 = y + rng.randint(-1, 4)
    pairs.append([_iso(y, m, rng.randint(1, 28)), _iso(y2, rng.randint(1, 12), rng.randint(1, 28))])
  return pairs


def installment_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for start, end in month_pairs(rng)[:200]:
    cases.append([rng.choice((1200.0, 1234.56, 0.05, 99999.99, rng.randint(1, 10**8) / 100)), start, end])
  cases += [[0.01, "2026-01-01", "2026-12-31"], [0.12, "2026-01-01", "2026-12-31"], [1.005, "2026-01-01", "2026-03-31"]]
  return cases


def duration_cases(rng: random.Random) -> list[list[object]]:
  """[start, end, options?] for checkPeriodDuration/validatePeriodDuration."""
  base = [
    ["2026-01-01", "2026-12-31"],
    ["2026-01-01", "2026-01-31"],
    ["2026-01-15", "2026-12-31"],
    ["2026-01-01", "2026-12-30"],
    ["2026-01-01", "2027-06-30"],
    ["2026-01-01", "2027-07-31"],
    ["2025-07-01", "2026-12-31"],
    ["2025-06-01", "2026-12-31"],
    ["2026-12-31", "2026-01-01"],
    ["2026-01-01", "2026-01-01"],
    ["2024-01-01", "2024-02-29"],
    ["2025-01-01", "2025-02-28"],
    ["2025-01-01", "2025-02-29"],
    ["2100-01-01", "2100-02-28"],
    ["2000-01-01", "2000-02-29"],
    ["2026-01-01", "2026-13-31"],
    ["2026-01-01", "2026-13-00"],
    ["2026-01-01", "2026-00-31"],
    ["0050-01-01", "0050-02-28"],
    ["0050-01-01", "0050-02-29"],
  ]
  for _ in range(800):
    y = rng.randint(1990, 2040)
    m = rng.randint(1, 12)
    start = _iso(y, m, rng.choice((1, 1, 1, rng.randint(2, 28))))
    ey, em = divmod(y * 12 + m - 1 + rng.randint(-2, 24), 12)
    end_day = rng.choice((28, 29, 30, 31, rng.randint(1, 31)))
    base.append([start, _iso(ey, em + 1, end_day)])
  cases: list[list[object]] = []
  for start, end in base:
    cases.append([start, end])
    cases.append([start, end, {"isFirstPeriod": True}])
    cases.append([start, end, {"isFirstPeriod": False}])
  return cases


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) if isinstance(a, float) else a for a in args]} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  dates = date_strings(rng)
  pairs = month_pairs(rng)
  BOOKKEEPING.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(COMPUTE, "computeInstallmentAmounts", amount_cases(rng), BOOKKEEPING / "accruals_compute_installment_amounts.expected.json.gz", t)
    record(COMPUTE, "computeInstallments", installment_cases(rng), BOOKKEEPING / "accruals_compute_installments.expected.json.gz", t)
    record(COMPUTE, "firstOfMonth", [[d] for d in dates], BOOKKEEPING / "accruals_first_of_month.expected.json.gz", t)
    record(COMPUTE, "dayAfter", [[d] for d in dates], BOOKKEEPING / "accruals_day_after.expected.json.gz", t)
    record(COMPUTE, "listCalendarMonths", pairs, BOOKKEEPING / "accruals_list_calendar_months.expected.json.gz", t)
    record(COMPUTE, "countCalendarMonths", pairs, BOOKKEEPING / "accruals_count_calendar_months.expected.json.gz", t)
    max_cases: list[list[object]] = [
      [],
      [None],
      ["2026-01-01"],
      ["2026-01-01", None, "2026-03-01"],
      ["", "2025-12-31"],
      ["2026-02-01", "2026-01-31", "2026-02-01"],
    ]
    max_cases += [rng.sample(dates[:40], rng.randint(1, 4)) for _ in range(100)]
    record(COMPUTE, "maxIsoDate", max_cases, BOOKKEEPING / "accruals_max_iso_date.expected.json.gz", t)
    durations = duration_cases(rng)
    record(DURATION, "checkPeriodDuration", durations, BOOKKEEPING / "check_period_duration.expected.json.gz", t)
    record(DURATION, "validatePeriodDuration", durations, BOOKKEEPING / "validate_period_duration.expected.json.gz", t)
    record(
      DURATION,
      "monthsBetween",
      [p for p in pairs if "-" in p[0][:5] and p[0][:4].isdigit() and p[1][:4].isdigit()],
      BOOKKEEPING / "months_between.expected.json.gz",
      t,
    )


if __name__ == "__main__":
  sys.exit(main())
