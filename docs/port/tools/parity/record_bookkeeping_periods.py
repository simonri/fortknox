"""Re-record the accrual-schedule and fiscal-period-duration parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_bookkeeping_periods.py     # writes the *.expected.json.gz files

Covers src/lib/bookkeeping/accruals/compute.ts (the öre split of a periodisering over its months, where
Math.round(total * 100) runs on a double, the re-plan of the months left after a change, the release dates and the ISO
month/day helpers) and
src/lib/bookkeeping/validate-period-duration.ts (BFL 3 kap. period shape). The inputs are seeded, so a re-record
against the same Accounted commit reproduces the files byte for byte.
"""

import json
import math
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


def release_date_cases(rng: random.Random, dates: list[str]) -> list[list[object]]:
  """[periodMonth, releaseDay] for deferralReleaseDate: no release day (null, undefined), every day 1..31 over short,
  long and leap months, days out of range or not whole, and the odd date strings."""
  undefined = {"$undefined": True}
  cases: list[list[object]] = [[d, day] for d in dates for day in (None, 15, 31)]
  for month in ("2026-01-01", "2026-02-01", "2028-02-01", "2100-02-01", "2026-04-01", "2026-12-01", "2026-02-17"):
    cases.append([month])
    cases += [[month, day] for day in (undefined, 0, -1, 32, 1.5, 30.999, encode(math.nan), encode(math.inf), *range(1, 32))]
  cases += [[_iso(rng.randint(1990, 2040), rng.randint(1, 12), 1), rng.randint(1, 31)] for _ in range(300)]
  return cases


def invoice_month_cases(rng: random.Random) -> list[list[object]]:
  """[invoiceDate, items] for invoiceMonthOnlyAccrualRows: rows inside, across and outside the invoice month, rows with
  a missing, null, undefined or empty date, and dates the YYYY-MM prefix compare never parses."""
  undefined = {"$undefined": True}
  inside = {"accrual_period_start": "2026-03-01", "accrual_period_end": "2026-03-31"}
  cases: list[list[object]] = [["2026-03-15", []]]
  rows: list[dict[str, object]] = [
    inside,
    {},
    {"accrual_period_start": "2026-03-01"},
    {"accrual_period_end": "2026-03-31"},
    {**inside, "accrual_period_start": None},
    {**inside, "accrual_period_end": None},
    {**inside, "accrual_period_start": undefined},
    {**inside, "accrual_period_end": undefined},
    {**inside, "accrual_period_start": ""},
    {**inside, "accrual_period_end": ""},
    {**inside, "accrual_period_end": "2026-04-30"},
    {**inside, "accrual_period_start": "2026-02-01"},
    {"accrual_period_start": "2025-03-01", "accrual_period_end": "2025-03-31"},
    {"accrual_period_start": "2026-03-31", "accrual_period_end": "2026-03-01"},
    {"accrual_period_start": "2026-03", "accrual_period_end": "2026-03-99"},
    {"accrual_period_start": "2026-3-01", "accrual_period_end": "2026-3-31"},
  ]
  for invoice_date in ("2026-03-15", "2026-03-31", "2026-03", "2026-3-15", "2025-03-15", "2026-04-01", ""):
    cases.append([invoice_date, rows])
    cases += [[invoice_date, [row]] for row in rows]
  for _ in range(300):
    items: list[dict[str, object]] = []
    for _ in range(rng.randint(1, 6)):
      first = rng.randint(1, 4)
      last = min(first + rng.choice((0, 0, 1)), 4)
      items.append(
        {"accrual_period_start": _iso(2026, first, rng.randint(1, 28)), "accrual_period_end": rng.choice((_iso(2026, last, 28), _iso(2026, last, 28), None))}
      )
    cases.append([_iso(2026, rng.randint(1, 4), rng.randint(1, 28)), items])
  return cases


def replan_cases(rng: random.Random) -> list[list[object]]:
  """[{totalAmount, periodStart, periodEnd, posted}] for replanPendingInstallments: nothing posted, a posted head of
  the period, gaps, a month before the new start, the same month posted twice, öre ties and drift in the amounts, and
  the three throws (a posted month after the new end, no month left, too little left to spread)."""

  def case(total: float, start: str, end: str, posted: list[tuple[str, float]]) -> list[object]:
    return [{"totalAmount": encode(total), "periodStart": start, "periodEnd": end, "posted": [{"period_month": m, "amount": encode(a)} for m, a in posted]}]

  year = ("2026-01-01", "2026-12-31")
  cases: list[list[object]] = [
    case(1200.0, *year, []),
    case(1200.0, *year, [("2026-01-01", 100.0)]),
    case(1000.0, *year, [("2026-01-01", 83.34), ("2026-02-01", 83.34)]),
    case(1000.0, *year, [("2026-03-01", 83.33), ("2026-07-01", 83.33)]),
    case(1000.0, "2026-03-15", "2026-06-10", [("2026-01-01", 250.0)]),
    case(1000.0, "2026-01-01", "2026-03-31", [("2026-01-01", 200.0), ("2026-01-01", 100.0)]),
    case(1000.0, "2026-01-01", "2026-03-31", [("2026-04-01", 100.0)]),
    case(1000.0, "2026-01-01", "2026-02-28", [("2026-01-01", 400.0), ("2026-02-01", 400.0)]),
    case(100.0, "2026-01-01", "2026-03-31", [("2026-01-01", 100.0)]),
    case(100.0, "2026-01-01", "2026-03-31", [("2026-01-01", 120.0)]),
    case(100.0, "2026-01-01", "2026-03-31", [("2026-01-01", 99.99)]),
    case(100.0, "2026-01-01", "2026-03-31", [("2026-01-01", 99.98)]),
    case(1000.0, "2026-06-01", "2026-03-31", []),
    case(1000.0, "2026-13-01", "2027-03-31", []),
    case(0.0, *year, []),
    case(-1200.0, *year, []),
  ]
  for total in (1.005, 2.675, 10.075, 8.675, 1234.565, 0.1 + 0.2, 19.99 * 3, 4503599627370.495, 99999999999.99):
    for paid in (0.0, 0.005, 1.005, 0.285, 0.1 + 0.2):
      cases.append(case(total, "2026-01-01", "2026-07-31", [("2026-01-01", paid)]))
  for _ in range(2000):
    start = rng.randint(2020 * 12, 2030 * 12)
    length = rng.randint(1, 36)
    end = start + length - 1
    total = rng.choice((rng.randint(1, 10**9) / 100, rng.randint(1, 10**8) / 1000, rng.randint(1, 500) / 100))
    posted_count = rng.randint(0, length) if rng.random() < 0.9 else length
    first = start - rng.choice((0, 0, 0, 1))
    months = sorted(rng.sample(range(first, end + 1), min(posted_count, end + 1 - first)))
    if rng.random() < 0.05:
      months.append(end + rng.randint(1, 3))
    share = total / length
    posted = [(_iso(m // 12, m % 12 + 1, 1), rng.choice((round(share, 2), share))) for m in months]
    cases.append(case(total, _iso(start // 12, start % 12 + 1, rng.randint(1, 28)), _iso(end // 12, end % 12 + 1, 28), posted))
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

    # A generator of their own, so the fixtures above keep their inputs.
    rng = random.Random(SEED + 1)
    record(COMPUTE, "lastOfMonth", [[d] for d in dates], BOOKKEEPING / "accruals_last_of_month.expected.json.gz", t)
    record(COMPUTE, "accruedCostReleaseDates", pairs, BOOKKEEPING / "accruals_accrued_cost_release_dates.expected.json.gz", t)
    record(COMPUTE, "deferralReleaseDate", release_date_cases(rng, dates), BOOKKEEPING / "accruals_deferral_release_date.expected.json.gz", t)
    record(COMPUTE, "invoiceMonthOnlyAccrualRows", invoice_month_cases(rng), BOOKKEEPING / "accruals_invoice_month_only_rows.expected.json.gz", t)
    record(COMPUTE, "replanPendingInstallments", replan_cases(rng), BOOKKEEPING / "accruals_replan_pending_installments.expected.json.gz", t)


if __name__ == "__main__":
  sys.exit(main())
