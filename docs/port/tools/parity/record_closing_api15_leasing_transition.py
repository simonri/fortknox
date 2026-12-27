"""Record the closing.api.15 (part 1) fixtures from Accounted (PLAN §6.2): finansiella leasingavtal over their years, and the
voucher of the transition to K3 with its opening deferred tax.

  docs/port/tools/parity/setup.sh                                               # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api15_leasing_transition.py  # writes three .expected.json.gz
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

type Row = dict[str, object]

YEARS = [[f"{year}-01-01", f"{year}-12-31"] for year in range(2024, 2034)]
BROKEN = [[f"{year}-07-01", f"{year + 1}-06-30"] for year in range(2023, 2033)]
SPLIT = [["2024-01-01", "2024-12-31"], ["2025-01-01", "2026-02-28"], ["2026-03-01", "2027-02-28"], ["2027-03-01", "2028-02-29"]]


def finance_lease() -> Iterator[list[object]]:
  rng = random.Random("closing.api.15 leasing")
  for index in range(700):
    per_year = rng.choice([1, 2, 4, 12])
    count = rng.choice([1, 2, 3 * per_year, 5 * per_year, 7 * per_year])
    payment = rng.choice([40_000, 3_000, 2_499.5, 12_345.67, round(rng.uniform(10, 90_000), 2)])
    residual = rng.choice([0, 0, 15_000, 8_888.88])
    rate = rng.choice([0, 4.25, 6, 10, 11.1111, 38.5])
    lease: Row = {
      "id": f"l-{index}",
      "name": "Grävmaskin",
      "startDate": rng.choice(["2024-01-01", "2024-07-01", "2025-03-01", "2025-12-01", "2026-02-01"]),
      # Between under the payments' sum (a higher effective rate) and far over it (the nuvärde).
      "fairValue": round((payment * count + residual) * rng.choice([0.6, 0.85, 0.97, 1.3]), 2),
      "payment": payment,
      "numberOfPayments": count,
      "periodsPerYear": per_year,
      "paymentsInAdvance": rng.random() < 0.6,
      "guaranteedResidual": residual,
      "annualRatePercent": rate,
      "directCosts": rng.choice([0, 0, 2_000, 1_234.56]),
      "usefulLifeMonths": rng.choice([7, 36, 60, 120]),
      "ownershipTransfers": rng.random() < 0.3,
    }
    yield [lease, [{"period_start": start, "period_end": end} for start, end in rng.choice([YEARS, BROKEN, SPLIT])]]


def transition_voucher() -> Iterator[list[object]]:
  rng = random.Random("closing.api.15 transition")

  def amount() -> float:
    return rng.choice([0, 0.01, 0.02, 12_500, 780_000, 1_234.565, round(rng.uniform(0, 5_000_000), 2)])

  accounts = ["1790", "1510", "1090", "1010", "1019", "2091", "2010", "2240", "1370", "2990", "5010", "8940", "179", "17900"]
  for _ in range(1500):
    manual = [
      {
        "label": rng.choice(["Garantiavsättning", " Pension "]),
        "nature": rng.choice(["asset", "liability"]),
        "carrying_amount": rng.choice([1, -1]) * amount(),
        "tax_value": amount(),
      }
      for _ in range(rng.choice([0, 0, 1, 2]))
    ]
    buildings = [
      {"kind": "building", "label": f"Hus {n}", "nature": "asset", "carryingAmount": amount(), "taxValue": amount()} for n in range(rng.choice([0, 1, 2]))
    ]
    adjustments = [
      {
        "account_number": rng.choice(accounts),
        "amount": rng.choice([1, -1]) * rng.choice([0, 0.004, 0.005, amount(), amount()]),
        "description": rng.choice(["Förutbetald hyra", " Upplupen kostnad ", " ", ""]),
      }
      for _ in range(rng.choice([0, 1, 1, 2, 4]))
    ]
    yield [
      {"loss_recognised": rng.random() < 0.5, "loss_reason": rng.choice([None, "  Ny storkund ", " "]), "manual_items": manual},
      amount(),
      buildings,
      {side: rng.choice([0, 0, round(amount(), 2)]) for side in ("liability", "asset")},
      adjustments,
    ]


def relief_rules() -> Iterator[list[object]]:
  yield []


def main() -> None:
  recordings = {"financeLease": finance_lease, "transitionVoucher": transition_voucher, "reliefRules": relief_rules}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_leasing_transition_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
