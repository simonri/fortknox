"""Re-record the invoicing.api.07 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api07.py  # writes the fixture below

Fixture (under invoicing/): late_payment_interest.expected.json.gz
  TS:     src/lib/invoices/late-payment-interest.ts#calculateLatePaymentInterest
  Python: api.invoices.late_payment_interest.calculate_late_payment_interest

The dröjsmålsränta cases cover every referensränta period and its switch dates (each half-year at its own rate), dates
before the table, overrides (0, fractions, none), private persons (the consumer ceiling, which only a rate above it meets), whole and öre amounts up to 10^7 whose interest lands on and
next to half an öre, due dates after, on and long before the as-of date, leap days, unparsable dates, out-of-range
days that V8 rolls into the next month (02-30, 02-31, 04-31) and ISO week dates that V8 rejects; a negative amount is
recorded as the throw.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261123

SWITCHES = ["2022-01-01", "2022-07-01", "2023-01-01", "2023-07-01", "2024-01-01", "2024-07-01", "2025-01-01", "2025-07-01", "2026-01-01", "2026-07-01"]


def late_interest(rng: random.Random) -> list[object]:
  if rng.random() < 0.2:
    due = rng.choice(SWITCHES)
    due = (date.fromisoformat(due) + timedelta(days=rng.choice([-1, 0, 1]))).isoformat()
  else:
    due = (date(2021, 6, 1) + timedelta(days=rng.randint(0, 2000))).isoformat()
  as_of = (date.fromisoformat(due) + timedelta(days=rng.choice([-30, -1, 0, 1, 2, 17, 30, 31, 59, 365, 366, 900, rng.randint(1, 1500)]))).isoformat()
  amount = rng.choice([0, 1, 100, 1000, 10_000, 12_345, 12_500, 0.01, 99.99, 1250.5]) if rng.random() < 0.4 else rng.randint(1, 1_000_000_000) / 100
  if rng.random() < 0.02:
    amount = -amount or -1
  override = rng.choice([None, None, None, 0, 0.05, 0.08, 0.105, 0.115, 0.1234567, 0.2, 0.25, 0.3])
  if rng.random() < 0.02:
    due = rng.choice(["", "2026-13-01", "not-a-date"])
  case: dict[str, object] = {"overdueAmount": amount, "dueDate": due, "asOfDate": as_of}
  if override is not None or rng.random() < 0.5:
    case["overrideRate"] = override
  if rng.random() < 0.4:
    case["consumer"] = rng.random() < 0.8
  return [case]


def record(module: str, export: str, cases: list[list[object]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(OUT / f"{out_name}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(SEED)
  cases = [late_interest(rng) for _ in range(3000)]
  # The test file's own cases, so the fixture pins them too.
  cases += [
    [{"overdueAmount": 10_000, "dueDate": "2026-04-15", "asOfDate": "2026-05-15"}],
    [{"overdueAmount": 12_345, "dueDate": "2026-04-15", "asOfDate": "2026-05-02", "overrideRate": 0.115}],
    [{"overdueAmount": 10_000, "dueDate": "2024-12-15", "asOfDate": "2025-02-15"}],
    [{"overdueAmount": 10_000, "dueDate": "2025-06-15", "asOfDate": "2025-07-15", "overrideRate": 0.25, "consumer": True}],
    [{"overdueAmount": 2.01, "dueDate": "2025-01-01", "asOfDate": "2026-01-01", "overrideRate": 0.5}],
    [{"overdueAmount": 10_000, "dueDate": "2024-02-29", "asOfDate": "2025-03-01"}],
  ]
  # Days V8 rolls over into the next month, and ISO week dates it refuses, on either side of the comparison.
  odd_days = ["2024-02-30", "2024-02-31", "2023-02-29", "2023-02-30", "2024-04-31", "2025-06-31", "2025-09-31", "2025-11-31", "2024-W01-1", "2024-W01", "2025-W52-7", "2024W011", "2024-001"]
  near = ["2024-02-28", "2024-02-29", "2024-03-01", "2024-04-30", "2024-05-01", "2025-06-30", "2025-07-01", "2024-01-10", "2025-12-31", "2026-01-01"]
  for odd in odd_days:
    for other in near:
      cases.append([{"overdueAmount": 1000, "dueDate": odd, "asOfDate": other}])
      cases.append([{"overdueAmount": 1000, "dueDate": other, "asOfDate": odd}])
  record("src/lib/invoices/late-payment-interest.ts", "calculateLatePaymentInterest", cases, "late_payment_interest")


if __name__ == "__main__":
  main()
