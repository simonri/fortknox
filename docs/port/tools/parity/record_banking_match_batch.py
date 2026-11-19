"""Re-record banking.api.02's match-batch parity fixture from Accounted (PLAN §6.2, the allocation total check).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_match_batch.py    # writes match_batch_allocation_total.expected.json.gz

Covers, through banking_match_batch_oracle.ts (matchTransactionBatch's own lines 296-299): the allocations summed in
doubles, roundOre on the sum, and the 0.005 tolerance either way against |transaction.amount|, over seeded batches of
1-8 allocations with two- and three-or-more-decimal amounts, .xx5 ties, double drift ([0.1, 0.2], [0.035, 0.3]),
exact, short and over-allocated transactions, and both signs of the bank line. The inputs are seeded, so a re-record
against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
ORACLE = "parity:banking_match_batch_oracle.ts"
SEED = 20261119

PINNED = [
  [[0.035, 0.3], 0.34],
  [[0.035, 0.3], -0.33],
  [[0.01, 2.675], 2.69],
  [[0.01, 2.675], 2.68],
  [[0.1, 0.2], 0.3],
  [[0.1, 0.2], -0.31],
  [[1.005], 1.01],
  [[1.005, 1.005], 2.01],
  [[10.075, 0.005], 10.08],
  [[0.004], 0.0],
  [[0.0049], 0.01],
]


def _amount(rng: random.Random) -> float:
  kind = rng.randrange(6)
  if kind == 0:
    return rng.randint(1, 10**7) / 100
  if kind == 1:
    return rng.randint(1, 10**6) / 1000
  if kind == 2:
    return rng.choice((0.1, 0.2, 0.3, 0.035, 1.005, 2.675, 10.075, 99.995, 0.005, 0.015, 1234.565, 0.0049))
  if kind == 3:
    return rng.randint(1, 10**7) / 10**4
  if kind == 4:
    return float(rng.randint(1, 100000))
  return rng.choice((33.33, 66.67, 100.01, 0.01, 0.001))


def _case(rng: random.Random) -> list[object]:
  amounts = [_amount(rng) for _ in range(rng.randint(1, 8))]
  exact = sum(amounts)
  shape = rng.randrange(6)
  if shape == 0:
    tx = round(exact, 2)
  elif shape == 1:
    tx = exact
  elif shape == 2:
    tx = round(exact + rng.choice((0.01, -0.01, 0.005, -0.005, 0.004, -0.004, 0.006, -0.006, 1, -1)), 3)
  elif shape == 3:
    tx = round(exact * rng.choice((0.5, 0.999, 1.001, 2)), 2)
  elif shape == 4:
    tx = _amount(rng)
  else:
    tx = round(exact, 3)
  if rng.random() < 0.5:
    tx = -tx
  return [amounts, tx]


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  cases = PINNED + [_case(rng) for _ in range(3000)]
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f)
  subprocess.run(
    ["node", str(RUN), ORACLE, "allocationTotalGate", f.name, "--out", str(BANKING / "match_batch_allocation_total.expected.json.gz")], check=True
  )


if __name__ == "__main__":
  main()
