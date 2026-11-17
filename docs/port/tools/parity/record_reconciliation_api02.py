"""Record the reconciliation.api.02 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reconciliation_api02.py

Fixtures, under services/api/src/api/tests/parity/reconciliation/:
- find_exact_covering_set.expected.json.gz: src/lib/reconciliation/covering-set.ts#findExactCoveringSet, against
  api.reconciliation.covering_set.find_exact_covering_set.
- linked_voucher_pick.expected.json.gz: reconciliation_oracle.ts#linkedVoucherPick (the bank row
  autoReconcileTransactionForLinkedVoucher picks, over in-memory tables), against
  api.reconciliation.bank_reconciliation.pick_voucher_link_transaction. Cases sit on the 0.005 bound the TS compares
  in doubles: 3-decimal movements and amounts (100.01 against 100.005, where the double gap is 0.00500000000000966),
  movements at the tolerance, both directions, foreign amount_in_currency legs, zero and wrong-side candidates, two
  candidates in the band, then seeded random pools around the bound.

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
    pool = [c(f"v{i}-{k}", round(rng.uniform(1, 50000), rng.choice((0, 2, 2, 2, 3))), rng.randint(0, 10)) for k in range(n)]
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


def sek(movement: Any) -> dict[str, Any]:
  """A SEK cash line moving `movement` (+ in = debit, - out = credit)."""
  if movement >= 0:
    return {"debit_amount": movement, "credit_amount": 0, "currency": "SEK", "amount_in_currency": None}
  return {"debit_amount": 0, "credit_amount": -movement, "currency": "SEK", "amount_in_currency": None}


def fx(movement: Any, currency: str = "EUR", sek_amount: Any = 1150) -> dict[str, Any]:
  """A foreign cash line: the SEK side gives the direction, amount_in_currency the magnitude."""
  side = {"debit_amount": sek_amount, "credit_amount": 0} if movement >= 0 else {"debit_amount": 0, "credit_amount": sek_amount}
  return {**side, "currency": currency, "amount_in_currency": abs(movement)}


def t(tid: str, amount: Any) -> dict[str, Any]:
  return {"id": tid, "amount": amount}


def pick_hand_cases() -> list[list[object]]:
  return [
    [sek(100.005), "SEK", [t("a", 100.01)]],
    [sek(100.005), "SEK", [t("a", "100.01")]],
    [sek(100.005), "SEK", [t("a", 100.0)]],
    [sek(100.005), "SEK", [t("a", 100)]],
    [sek(-100.005), "SEK", [t("a", -100.01)]],
    [sek(-100.005), "SEK", [t("a", -100)]],
    [sek(100.01), "SEK", [t("a", 100.005)]],
    [sek(100.01), "SEK", [t("a", 100.015)]],
    [sek(100.01), "SEK", [t("a", 100.004)]],
    [sek(100.01), "SEK", [t("a", 100.006)]],
    [sek(100.01), "SEK", [t("a", 100.01)]],
    [sek(0.015), "SEK", [t("a", 0.01)]],
    [sek(0.015), "SEK", [t("a", 0.02)]],
    [sek(1.005), "SEK", [t("a", 1.0)]],
    [sek(1.005), "SEK", [t("a", 1.01)]],
    [sek(10.235), "SEK", [t("a", 10.24)]],
    [sek(10.235), "SEK", [t("a", 10.23)]],
    [sek(12345.675), "SEK", [t("a", 12345.68)]],
    [sek(12345.675), "SEK", [t("a", 12345.67)]],
    [sek(1000000.005), "SEK", [t("a", 1000000.01)]],
    [sek(1000000.005), "SEK", [t("a", 1000000)]],
    [sek(0.005), "SEK", [t("a", 0.005)]],
    [sek(0.004), "SEK", [t("a", 0.004)]],
    [sek(-0.005), "SEK", [t("a", -0.005)]],
    [sek(0.006), "SEK", [t("a", 0.006)]],
    [sek(0.006), "SEK", [t("a", 0.001)]],
    [sek(0.006), "SEK", [t("a", 0.011)]],
    [sek(0), "SEK", [t("a", 0)]],
    [sek(100), "SEK", [t("a", -100)]],
    [sek(100), "SEK", [t("a", 0)]],
    [sek(100), "SEK", [t("a", 100), t("b", 100.004)]],
    [sek(100.005), "SEK", [t("a", 100.01), t("b", 100.0)]],
    [sek(100.005), "SEK", [t("a", 100.01), t("b", 100.009)]],
    [sek(100), "SEK", [t("a", None)]],
    [sek(100), "SEK", []],
    [{"debit_amount": "100.005", "credit_amount": "0", "currency": "SEK", "amount_in_currency": None}, "SEK", [t("a", "100.01")]],
    [{"debit_amount": 200.005, "credit_amount": 100, "currency": "SEK", "amount_in_currency": None}, "SEK", [t("a", 100.01)]],
    [{"debit_amount": 200.015, "credit_amount": 100.01, "currency": "SEK", "amount_in_currency": None}, "SEK", [t("a", 100.01)]],
    [fx(100.005), "EUR", [t("a", 100.01)]],
    [fx(100.005), "EUR", [t("a", 100.0)]],
    [fx(-100.005), "EUR", [t("a", -100.01)]],
    [fx(100.01), "EUR", [t("a", 100.005)]],
    [fx(0.005), "EUR", [t("a", 0.005)]],
    [{"debit_amount": 1150, "credit_amount": 0, "currency": "EUR", "amount_in_currency": None}, "EUR", [t("a", 100)]],
    [{"debit_amount": 1150, "credit_amount": 0, "currency": "USD", "amount_in_currency": 100}, "EUR", [t("a", 100)]],
    [{"debit_amount": 0, "credit_amount": 0, "currency": "EUR", "amount_in_currency": 100}, "EUR", [t("a", 100)]],
  ]


def pick_random_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for i in range(600):
    base = round(rng.uniform(0.01, 10 ** rng.randint(1, 7)), 2)
    movement = round(base + rng.choice((0, 0.005, -0.005, 0.004, -0.004, 0.006)), 3)
    if rng.random() < 0.3:
      movement = -movement
    pool = []
    for k in range(rng.randint(0, 4)):
      delta = rng.choice((0, 0.005, -0.005, 0.01, -0.01, 0.004, 0.006, 0.0049, 0.0051, 1))
      amount: Any = round(abs(movement) + delta, rng.choice((2, 3, 4)))
      if movement < 0 and rng.random() < 0.9:
        amount = -amount
      if rng.random() < 0.1:
        amount = str(amount)
      pool.append(t(f"r{i}-{k}", amount))
    line = fx(movement) if rng.random() < 0.25 else sek(movement)
    cases.append([line, line["currency"], pool])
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
    out = OUT / "linked_voucher_pick.expected.json.gz"
    inputs = Path(tmp) / "pick_cases.json"
    pick_cases = pick_hand_cases() + pick_random_cases(rng)
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in pick_cases]}, ensure_ascii=False))
    subprocess.run(
      ["node", str(RUN), "parity:reconciliation_oracle.ts", "linkedVoucherPick", str(inputs), "--out", str(out)],
      check=True,
      env=dict(os.environ),
    )


if __name__ == "__main__":
  main()
