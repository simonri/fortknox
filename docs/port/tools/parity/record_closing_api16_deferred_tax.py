"""Record the closing.api.16 (part 2) fixtures from Accounted (PLAN §6.2): the uppskjuten skatt a K3 year proposes and its
movements.

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api16_deferred_tax.py   # writes two .expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

PERIOD = {"id": "fp-2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}

type Row = dict[str, object]


def amount(rng: random.Random) -> float:
  return rng.choice([0, 0.01, 0.02, 12_500, 100_000, 780_000.5, round(rng.uniform(0, 5_000_000), 2)])


def trial_balance(rng: random.Random) -> list[Row]:
  """2240 and 1370 as the ledger holds them, now and then on the wrong side, beside an account that is not deferred tax."""
  sides = ("opening_debit", "opening_credit", "closing_debit", "closing_credit")
  return [
    {"account_number": account, **{side: rng.choice([0, 0, amount(rng)]) for side in sides}} for account in ("1370", "1930", "2240") if rng.random() < 0.5
  ]


def deferred_tax_proposal() -> Iterator[list[object]]:
  rng = random.Random("closing.api.16 deferred tax proposal")
  for _ in range(2500):
    manual = [
      {
        "label": rng.choice(["Garantiavsättning", " Pension ", "Pension", *([""] if rng.random() < 0.1 else [])]),
        "nature": rng.choice(["asset", "liability"]),
        "carrying_amount": rng.choice([1, -1]) * rng.choice([amount(rng), 1_234.565]),
        "tax_value": amount(rng),
      }
      for _ in range(rng.choice([0, 0, 1, 3]))
    ]
    recognised = rng.random() < 0.5
    saved = {"loss_recognised": recognised, "loss_reason": "Ny storkund" if recognised else None, "manual_items": manual}
    buildings = [
      {"assetId": f"a-{n}", "name": f"Hus {n}", "carryingAmount": amount(rng), "taxValue": amount(rng)} for n in range(rng.choice([0, 0, 1, 2]))
    ]
    yield [
      {
        "framework": rng.choice(["k2", *["k3"] * 9]),
        "period": PERIOD,
        "assessment": saved if rng.random() < 0.7 else None,
        "buildings": buildings,
        "trial_balance": trial_balance(rng),
        "closing_deficit": rng.choice([-500, 0, 0.005, amount(rng), amount(rng)]),
      }
    ]


def deferred_tax_movements() -> Iterator[list[object]]:
  rng = random.Random("closing.api.16 deferred tax movements")
  for _ in range(1500):
    years = [year for year in range(2023, 2028) if rng.random() < 0.5]
    items = [
      {
        "kind": rng.choice(["loss_carryforward", "building", "manual"]),
        "deferred_tax": rng.choice([1, -1]) * rng.choice([20_600, round(rng.uniform(0, 100_000), 2)]),
        "fiscal_period_id": f"fp-{year}",
        "period_end": f"{year}-12-31",
      }
      for year in years
      for _ in range(rng.choice([1, 2, 4]))
    ]
    yield [{"period": PERIOD, "trial_balance": trial_balance(rng), "items": items}]


def main() -> None:
  recordings = {"deferredTaxProposal": deferred_tax_proposal, "deferredTaxMovements": deferred_tax_movements}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_deferred_tax_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
