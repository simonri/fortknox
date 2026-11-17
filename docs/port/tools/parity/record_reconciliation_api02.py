"""Record the reconciliation.api.02 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reconciliation_api02.py

Fixture, under services/api/src/api/tests/parity/reconciliation/:
- find_exact_covering_set.expected.json.gz: src/lib/reconciliation/covering-set.ts#findExactCoveringSet, against
  api.reconciliation.covering_set.find_exact_covering_set.

Hand-built cases around every rule (the öre conversion of doubles such as 400.01, 999.99, 0.1 + 0.2 and half-öre
amounts, non-positive targets and candidates, candidates above the target, the size cap and the pool cap, the
smallest-set-first and closest-date tie-breaks, equal-distance sets where the first found wins, and the sort on
distance, amount and id), then seeded random pools that contain a planted set of one to five vouchers.

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
RUN = HERE / "run.mjs"
OUT = ROOT / "services/api/src/api/tests/parity/reconciliation"


def c(cid: str, amount: Any, days: Any = 0, **extra: Any) -> dict[str, Any]:
  return {"id": cid, "amount": amount, "dateDistanceDays": days, **extra}


def hand_cases() -> list[list[object]]:
  cases: list[list[object]] = [
    [100, []],
    [0, [c("a", 100)]],
    [-100, [c("a", 100)]],
    [0.004, [c("a", 0.004)]],
    [0.005, [c("a", 0.005)]],
    [0.01, [c("a", 0.01)]],
    [1000, [c("a", 999), c("b", 1000), c("c", 1)]],
    [88250, [c("A57", 62500), c("A58", 25750), c("A56", 150)]],
    [1000, [c("pair-1", 400, 0), c("pair-2", 600, 0), c("single", 1000, 3)]],
    [1000, [c("far", 1000, 6), c("near", 1000, 1)]],
    [1000, [c("a", 999.99)]],
    [1000.01, [c("a", 600), c("b", 400.01)]],
    [1000, [c("a", 600), c("b", 400.01)]],
    [0.3, [c("a", 0.1), c("b", 0.2)]],
    [0.3, [c("a", 0.1), c("b", 0.2), c("c", 0.3, 5)]],
    [1.005, [c("a", 1.005)]],
    [1.015, [c("a", 1.005), c("b", 0.01)]],
    [10.235, [c("a", 10.235)]],
    [500, [c("big", 5000), c("zero", 0), c("neg", -500), c("ok", 500)]],
    [1000, [c("a", 100), c("b", 200), c("c", 300), c("d", 400)], {"maxSize": 3}],
    [1000, [c("a", 100), c("b", 200), c("c", 300), c("d", 400)], {"maxSize": 4}],
    [1000, [c("a", 100), c("b", 200), c("c", 300), c("d", 400)], {"maxSize": 0}],
    [1000, [c("near-1", 100, 0), c("near-2", 200, 0), c("far-1", 700, 5)], {"maxCandidates": 2}],
    [1000, [c("near-1", 100, 0), c("near-2", 200, 0), c("far-1", 700, 5)], {"maxCandidates": 3}],
    [100, [c("a", 100)], {"maxCandidates": 0}],
    [100, [c("a", 100)], {"maxCandidates": -3, "maxSize": -1}],
    # Equal distance: the first set the walk finds stays (strict <).
    [300, [c("x", 100, 1), c("y", 200, 1), c("z", 150, 1), c("w", 150, 1)]],
    [300, [c("x", 100, 2), c("y", 200, 0), c("z", 150, 1), c("w", 150, 1)]],
    # Sort ties: same distance and amount, ordered by id.
    [100, [c("b", 100, 2), c("a", 100, 2), c("c", 100, 1)]],
    [100, [c("b", 100, 2), c("a", 100, 2)]],
    [300, [c("m", 100, 0), c("n", 200, 0), c("o", 300, 9)]],
    # Extra keys come back as passed.
    [250, [c("e1", 100, 1, voucher="A1", entry_date="2026-07-31"), c("e2", 150, 2, voucher="A2")]],
    [62500.5, [c("a", 62500.5)]],
    [12345.67, [c("a", 12345.66), c("b", 0.01), c("c", 12345.67, 30)]],
  ]
  return cases


def random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(400):
    n = rng.randint(1, 60)
    pool = [
      c(f"v{i}-{k}", round(rng.uniform(1, 50000), rng.choice((0, 2, 2, 2, 3))), rng.randint(0, 10))
      for k in range(n)
    ]
    planted = rng.sample(pool, k=min(len(pool), rng.randint(1, 5)))
    target: Any = round(sum(p["amount"] for p in planted), 2)
    if rng.random() < 0.15:
      target = round(target + rng.choice((0.01, -0.01, 0.004, 0.005)), 3)
    opts: dict[str, Any] = {}
    if rng.random() < 0.2:
      opts["maxSize"] = rng.randint(1, 5)
    if rng.random() < 0.2:
      opts["maxCandidates"] = rng.randint(1, 60)
    cases.append([target, pool, opts] if opts else [target, pool])
  # A busy account, as the TS test builds it.
  many = [c(f"v{k}", 100 + (k % 37) * 13, k % 8) for k in range(200)]
  cases.append([100 + 113 + 126 + 139, many])
  return cases


def main() -> None:
  rng = random.Random(20261117)
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    out = OUT / "find_exact_covering_set.expected.json.gz"
    inputs = Path(tmp) / "cases.json"
    cases = hand_cases() + random_cases(rng)
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
    subprocess.run(
      ["node", str(RUN), "src/lib/reconciliation/covering-set.ts", "findExactCoveringSet", str(inputs), "--out", str(out)],
      check=True,
      env=dict(os.environ),
    )


if __name__ == "__main__":
  main()
