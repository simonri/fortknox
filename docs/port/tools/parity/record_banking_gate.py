"""Re-record the banking gate's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                            # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_gate.py

Covers, through banking_gate_oracle.ts:
- ensureFiscalPeriod's räkenskapsår (categorize-core.ts and the categorize route): every start month 1-12 against
  dates on either side of the start-month boundary, every month of 2023-2025 and leap/non-leap years around a
  February end (start month 3: 2024-02-29 vs 2023-02-28), year turns and seeded dates 1990-2099;
- the book route's TRANSACTION_BOOK_BANK_LINE_DIRECTION texts: withdrawals and deposits, -0, öre halves, large
  amounts, and SEK, EUR, USD and null currencies.
Recorded under TZ=UTC (run.mjs's pin; Accounted ran in UTC, and `new Date('YYYY-MM-DD')` is UTC midnight). Seeded: a
re-record against the same Accounted commit is byte-identical.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
ORACLE = "parity:banking_gate_oracle.ts"
SEED = 20261119


def _fiscal_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for start in range(1, 13):
    for year in (2023, 2024, 2025):
      for month in range(1, 13):
        for day in (1, 15, 28):
          cases.append([f"{year}-{month:02d}-{day:02d}", start])
    for date in ("2024-02-29", "2023-12-31", "2024-01-01", "2099-12-31", "2000-02-29", "1999-12-31"):
      cases.append([date, start])
  for _ in range(1000):
    year = rng.randint(1990, 2099)
    month = rng.randint(1, 12)
    day = rng.randint(1, 28)
    cases.append([f"{year}-{month:02d}-{day:02d}", rng.randint(1, 12)])
  return cases


def _direction_cases(rng: random.Random) -> list[list[object]]:
  amounts: list[object] = [1, -1, 0, {"$num": "-0"}, 0.005, -0.005, 1.005, -2.675, 1616, -1616, 11500.5, -98565.25, 1e7, -123456789.125, 0.1]
  cases: list[list[object]] = []
  for amount in amounts:
    for currency in ("SEK", "EUR", "USD", None):
      cases.append([amount, currency, "1930"])
  for _ in range(400):
    amount = rng.choice([rng.randrange(-10**8, 10**8) / 100, round(rng.uniform(-1e5, 1e5), 3)])
    cases.append([amount, rng.choice(["SEK", "EUR", "USD", "NOK", None]), rng.choice(["1930", "1940", "1910"])])
  return cases


def _record(export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), ORACLE, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  _record("fiscalPeriodForDate", _fiscal_cases(rng), "fiscal_period_for_date.expected.json.gz")
  _record("bankLineDirectionRefusal", _direction_cases(rng), "bank_line_direction_refusal.expected.json.gz")


if __name__ == "__main__":
  main()
