"""Record the closing.api.15 (part 2) fixtures from Accounted (PLAN §6.2): a year of the underskottsregister (IL 40 kap.), and the
pågående-arbeten adjustment (K3 kapitel 23) with its note facts.

  docs/port/tools/parity/setup.sh                                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api15_loss_contract_revenue.py   # writes two .expected.json.gz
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


def loss_year() -> Iterator[list[object]]:
  rng = random.Random("closing.api.15 loss")

  def amount() -> float:
    return rng.choice([0, 0.01, 100_000, 250_000, 1_234_567.89, round(rng.uniform(0, 2_000_000), 2)])

  for _ in range(2500):
    group = rng.choice([None, None, {"kind": "change_year"}, {"kind": "continuing", "pool": rng.choice([None, amount(), amount()])}])
    yield [
      {
        "broughtForward": amount(),
        "resultBeforeDeficit": rng.choice([None, amount(), amount(), -amount()]),
        "groupContributionsReceived": rng.choice([0, amount()]),
        "amountBlock": rng.choice([None, {"acquisitionCost": rng.choice([None, amount(), amount()]), "capitalContributions": rng.choice([0, amount()])}]),
        "groupBlock": group,
        "manualAmountBlockReduction": rng.choice([None, None, None, amount()]),
        "manualGroupBlockReduction": rng.choice([None, None, None, amount()]),
      }
    ]


def contract_revenue() -> Iterator[list[object]]:
  rng = random.Random("closing.api.15 contract revenue")

  def amount() -> float:
    return rng.choice([0, 0.01, 300_000, 800_000, 333_333.33, round(rng.uniform(0, 3_000_000), 2)])

  def balances() -> dict[str, float]:
    return {account: rng.choice([1, -1]) * amount() for account in ("1620", "2450", "2290", "1471", "2431", "3095") if rng.random() < 0.4}

  for _ in range(2000):
    contracts = [
      {
        "id": f"c{index}",
        "name": f"Uppdrag {index}",
        "kind": rng.choice(["fast_pris", "fast_pris", "lopande_rakning"]),
        "uppdragsinkomst": amount(),
        "beraknade_totala_utgifter": amount(),
        "nedlagda_utgifter": amount(),
        "fakturerat": amount(),
        "innehallna_belopp": rng.choice([0, amount()]),
        "tillforlitligt_utfall": rng.random() < 0.7,
        "fardigstallandegrad_metod": rng.choice(["utgifter", "utgifter", "undersokning", "fysisk"]),
        "angiven_fardigstallandegrad": rng.choice([None, 0, 0.6, 1, round(rng.random(), 4)]),
        "ersattningsbara_utgifter": rng.choice([None, amount()]),
        "upparbetat_lopande": rng.choice([None, amount(), amount()]),
        "vasentligen_fullgjort": rng.random() < 0.3,
      }
      for index in range(rng.choice([0, 1, 2, 3, 5]))
    ]
    yield [rng.choice(["successiv", "successiv", "fardigstallande"]), contracts, balances(), balances()]


def main() -> None:
  recordings = {"lossYear": loss_year, "contractRevenue": contract_revenue}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_loss_contract_revenue_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
