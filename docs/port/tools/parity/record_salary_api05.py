"""Record the salary.api.05 parity fixtures from Accounted (PLAN §6.2): medelantal anställda, the FTE average the
årsredovisning note and the iXBRL fact disclose.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api05.py          # writes the *.expected.json.gz files

| Fixture (under salary/)                       | TS                                                          | Python                                              |
| --------------------------------------------- | ----------------------------------------------------------- | --------------------------------------------------- |
| compute_medelantal.expected.json.gz           | src/lib/salary/medelantal.ts#computeMedelantalAnstallda     | api.salary.medelantal.compute_medelantal_anstallda  |
| resolve_medelantal.expected.json.gz           | src/lib/salary/medelantal.ts#resolveMedelantalAnstallda     | api.salary.medelantal.resolve_medelantal_anstallda  |

The grid covers calendar and brutna räkenskapsår (leap years included), reversed periods, hires and terminations on
and around the period bounds, degrees from 0 to above 100 with fractions, averages landing exactly on a half (JS
Math.round rounds it up), overrides that are set, zero, negative, fractional and absent, and date strings where V8
and date.fromisoformat disagree (a day past the month's end rolls forward in V8; '20250101' is NaN). Seeded, so a re-record
reproduces the files.
"""

import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
SALARY = HERE.parents[3] / "services/api/src/api/tests/parity/salary"
SEED = 20261122

PERIODS = [
  ("2025-01-01", "2025-12-31"),
  ("2024-01-01", "2024-12-31"),
  ("2025-07-01", "2026-06-30"),
  ("2023-05-01", "2024-04-30"),
  ("2026-01-01", "2026-06-30"),
  ("2025-01-01", "2026-06-30"),
  ("2025-01-01", "2024-12-31"),
  ("2025-03-15", "2025-03-15"),
]

MALFORMED_PERIODS = [
  ("2025-02-29", "2025-12-31"),
  ("2025-01-01", "2025-02-30"),
  ("2025-01-01", "2025-04-31"),
  ("2024-02-30", "2024-12-31"),
  ("2025-01-01", "2025-02-31"),
  ("2025-02-00", "2025-12-31"),
  ("2025-00-10", "2025-12-31"),
  ("2025-01-01", "2025-13-01"),
  ("2025-01-01", "2025-02-32"),
  ("20250101", "2025-12-31"),
  ("2025-01-01", "20251231"),
  ("2025-1-01", "2025-12-31"),
  ("2025-01-01T00:00:00", "2025-12-31"),
  ("", "2025-12-31"),
]

MALFORMED_EMPLOYMENTS = [
  ("2025-02-30", None),
  ("2025-04-31", "2025-09-31"),
  ("2025-06-01", "2025-11-31"),
  ("2025-02-00", None),
  ("20250301", None),
  ("2025-03-01", "20250901"),
  ("2025-13-01", "2025-12-15"),
]


def _iso(d: date) -> str:
  return d.isoformat()


def _employee(rng: random.Random, start: date, end: date) -> dict[str, object]:
  span = (end - start).days
  hire = start + timedelta(days=rng.randint(-400, max(span, 0) + 60))
  roll = rng.random()
  if roll < 0.5:
    leave = None
  else:
    leave = _iso(hire + timedelta(days=rng.randint(0, 500)))
  return {
    "employment_start": _iso(hire),
    "employment_end": leave,
    "employment_degree": rng.choice([100, 100, 100, 50, 75, 80, 62.5, 0, 120, 33.33, rng.randint(1, 100)]),
  }


def compute_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [
    [[], "2025-01-01", "2025-12-31"],
    [[{"employment_start": "2024-01-01", "employment_end": None, "employment_degree": 50}], "2025-01-01", "2025-12-31"],
    [[{"employment_start": "2025-07-01", "employment_end": None, "employment_degree": 100}], "2025-01-01", "2025-12-31"],
    [[{"employment_start": "2025-03-01", "employment_end": "2025-08-31", "employment_degree": 80}], "2025-01-01", "2025-12-31"],
    [[{"employment_start": "2026-01-01", "employment_end": None, "employment_degree": 100}], "2025-07-01", "2026-06-30"],
    # 1.5 FTE exactly: three half-time employees all year.
    [[{"employment_start": "2020-01-01", "employment_end": None, "employment_degree": 50}] * 3, "2025-01-01", "2025-12-31"],
  ]
  # Date strings V8 parses differently from date.fromisoformat: an overflowing day rolls forward, other shapes are NaN.
  for start_iso, end_iso in MALFORMED_PERIODS:
    out.append([[{"employment_start": "2020-01-01", "employment_end": None, "employment_degree": 100}], start_iso, end_iso])
  for hire, leave in MALFORMED_EMPLOYMENTS:
    out.append([[{"employment_start": hire, "employment_end": leave, "employment_degree": 100}], "2025-01-01", "2025-12-31"])
  while len(out) < n:
    start_iso, end_iso = rng.choice(PERIODS)
    start, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
    employees = [_employee(rng, min(start, end), max(start, end)) for _ in range(rng.choice([0, 1, 1, 2, 3, 5, 12]))]
    out.append([employees, start_iso, end_iso])
  return out


def resolve_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for employees, start, end in compute_cases(rng, n):
    override = rng.choice([None, None, 0, 1, 3, -1, 2.5, 1.49, 7.5, 0.5])
    out.append([override, employees, start, end])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/salary/medelantal.ts", "computeMedelantalAnstallda", compute_cases(rng, 1_000), SALARY / "compute_medelantal.expected.json.gz", t)
    record("src/lib/salary/medelantal.ts", "resolveMedelantalAnstallda", resolve_cases(rng, 1_000), SALARY / "resolve_medelantal.expected.json.gz", t)


if __name__ == "__main__":
  main()
