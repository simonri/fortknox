"""Records the monthly breakdown and the KPI report's trial balance rows (reports.api.06) against Node (reports_kpi_oracle.ts):

  docs/port/tools/parity/setup.sh                              # once
  python3 -I docs/port/tools/parity/record_reports_kpi.py      # writes tests/parity/reports/{months,kpi_balance_rows}.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the files.
"""

import gzip
import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
ACCOUNTS = ("1510", "1930", "2091", "2440", "2611", "2641", "3001", "3740", "4010", "5010", "6071", "7010", "8410", "8999")

rng = random.Random(20261227)


def kronor() -> float:
  """Whole kronor or öre: Node's doubles drift off an exact half öre that a sum of fractions lands on, and Decimal does not."""
  return round(rng.uniform(0, 10 ** rng.randint(0, 7)), rng.choice((0, 2, 2, 2)))


def months_case() -> list[Any]:
  """A räkenskapsår of up to 18 months, buckets repeated, missing and outside it."""
  start = date(rng.randint(2019, 2027), rng.randint(1, 12), rng.choice((1, 1, 17)))
  end = start + timedelta(days=rng.randint(1, 548))
  first, length = start.year * 12 + start.month - 1, (end.year - start.year) * 12 + end.month - start.month
  buckets = []
  for _ in range(rng.randint(0, 20)):
    year, month0 = divmod(first + rng.randint(-1, length + 1), 12)
    buckets.append({"year": year, "month0": month0, "income": rng.choice((1, 1, -1)) * kronor(), "expenses": rng.choice((1, 1, -1)) * kronor()})
  return [start.isoformat(), end.isoformat(), buckets]


def sums() -> list[dict[str, Any]]:
  return [{"account_number": rng.choice(ACCOUNTS), "debit": kronor(), "credit": kronor()} for _ in range(rng.randint(0, 12))]


def balance_case() -> list[Any]:
  chart = [{"account_number": a, "name": f"Konto å {a}", "class": int(a[0])} for a in ACCOUNTS if rng.random() < 0.7]
  return [sums(), rng.choice((None, [], sums(), sums())), sums(), chart]


def record(export: str, args: list[list[Any]], out: Path) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    fixture, raw = Path(tmp) / "cases.json", Path(tmp) / "recorded.json"
    fixture.write_text(json.dumps({"cases": [{"args": a} for a in args]}, ensure_ascii=False))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_kpi_oracle.ts", export, str(fixture), "--out", str(raw)], check=True)
    with out.open("wb") as fh, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0, filename="") as gz:
      gz.write(raw.read_bytes())


if __name__ == "__main__":
  record("months", [months_case() for _ in range(300)], OUT / "months.expected.json.gz")
  record("balanceRows", [balance_case() for _ in range(300)], OUT / "kpi_balance_rows.expected.json.gz")
