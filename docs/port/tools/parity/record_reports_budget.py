"""Records a budget's spread and its copy of last year's actuals (reports.api.10) against Node (reports_budget_oracle.ts):

  docs/port/tools/parity/setup.sh                            # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_budget.py # writes budget_spread and budget_copy.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261228)


def year(length: int) -> list[str]:
  first = 2026 * 12 + rng.choice([0, 0, 0, 6, rng.randrange(12)])
  return [f"{n // 12}-{n % 12 + 1:02d}" for n in range(first, first + length)]


def amount() -> float:
  shape = rng.choice(["ore", "kronor", "small", "zero"])
  size = {"ore": rng.randint(1, 900_000_000) / 100, "kronor": rng.randint(1, 5_000_000), "small": rng.randint(1, 300) / 100, "zero": 0}[shape]
  return rng.choice([1, 1, -1]) * size


def actuals(account: str | None = None) -> list[dict[str, Any]]:
  """An account's booked months of a year of 1 to 18 months, one or a few of them against the year's direction."""
  months = year(rng.choice([1, 6, 12, 12, 12, 18]))
  sign = rng.choice([1, -1])
  rows = [{"month": m, "amount": sign * (abs(amount()) if rng.random() < 0.9 else -abs(amount())) + 0} for m in months if rng.random() < 0.8]
  return [{"account_number": account, **row} for row in rows] if account else rows


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case} for case in cases]}))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_budget_oracle.ts", function, str(inputs), "--out", str(OUT / name)], check=True)


def main() -> None:
  lengths = [12, 12, 12, 6, 7, 18, 1]
  spreads = [[amount() + 0, year(rng.choice(lengths)), actuals()] for _ in range(600)]
  copies = []
  for _ in range(300):
    accounts = rng.sample(["3001", "3010", "4010", "5010", "8410", "8990", "8999"], rng.randint(1, 4))
    rows = [row for account in accounts for row in actuals(account)]
    copies.append([rows, year(rng.choice(lengths)), rng.choice([0, 5, -10, 2.5, -100, 1000, 0.1, 3.333, rng.randint(-1000, 5000) / 100])])
  # Yearly amounts finer than an öre, whose last month can land on an exact half öre.
  fine = [1.005, 1234.565, 12000.015, *(rng.choice([1, -1]) * rng.randint(1, 90_000_000) / 1000 for _ in range(300))]
  record("budgetSpread", [*spreads, *([total, year(12), actuals()] for total in fine)], "budget_spread.expected.json.gz")
  record("budgetCopy", copies, "budget_copy.expected.json.gz")


if __name__ == "__main__":
  main()
