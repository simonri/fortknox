"""Record the opening balance split's parity fixture from Accounted (PLAN 6.2; import_export.api.08).

  docs/port/tools/parity/setup.sh                                                  # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_opening_balance_split.py  # writes import_export/split_opening_balance

| Fixture (under import_export/) | TS                                                             | Python                                    |
| ------------------------------ | -------------------------------------------------------------- | ----------------------------------------- |
| split_opening_balance          | src/lib/import/opening-balance/split-per-project.ts, its pure  | api.sie.opening_balance.split_per_project |
|                                | half, through the oracle                                       |                                           |

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/split_opening_balance.expected.json.gz"
ORACLE = HERE / "import_export_opening_balance_split_oracle.ts"
ACCOUNTS = ["1470", "1510", "1930", "2440", "2611", "1229"]
CODES = [f"P{number}" for number in range(1, 13)]


def _amount(rng: random.Random) -> float:
  return rng.choice([0, 0.001, 1.005, 0.1 + 0.2, 1 / 3, 100, -100, round(rng.uniform(-5000, 5000), 2), rng.uniform(-50, 50)])


def _bag(rng: random.Random) -> dict[str, str]:
  bag = {"6": rng.choice(CODES)}
  if rng.random() < 0.15:
    bag["10"] = rng.choice(["Ö", "A"])
  return bag


def _case(rng: random.Random) -> list[Any]:
  objects: list[tuple[str, list[dict[str, Any]]]] = []
  lines: list[dict[str, Any]] = []

  def book(account: str, amount: float, bag: dict[str, str]) -> None:
    signed = round(amount, 2)
    lines.append(
      {
        "id": f"line-{rng.randrange(16**6):06x}",
        "account_number": account,
        "debit_amount": max(signed, 0),
        "credit_amount": max(-signed, 0),
        "line_description": rng.choice([None, f"IB {account}"]),
        "dimensions": bag,
        "currency": rng.choices(["SEK", None, "EUR"], [90, 6, 4])[0],
      }
    )

  for account in rng.sample(ACCOUNTS, rng.randint(1, 5)):
    bags = {json.dumps(bag, sort_keys=True): bag for bag in (_bag(rng) for _ in range(rng.randint(0, 12)))}
    parts = [{"dimensions": bag, "amount": _amount(rng)} for bag in bags.values()]
    if rng.random() < 0.9:
      objects.append((account, parts))
    shape = rng.random()
    if shape < 0.3:
      # Already split, whole or in part, as an interrupted run leaves it.
      for part in parts[: rng.randint(0, len(parts))]:
        book(account, part["amount"], part["dimensions"])
    elif shape < 0.4:
      book(account, _amount(rng), _bag(rng))
    elif shape < 0.5:
      book(account, _amount(rng), {"1": "K1"})
    if rng.random() < 0.9:
      book(account, _amount(rng), {})
  documented = [line["id"] for line in lines if rng.random() < 0.05]
  return [lines, objects, rng.choice([None, ["6"], ["6", "10"]]), documented, rng.choice([2, 4, 8, 100])]


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / "split_opening_balance.json"
    fixture.write_text(json.dumps({"cases": [{"args": _case(rng)} for _ in range(600)]}))
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), "split", str(fixture), "--out", str(OUT)], check=True)


if __name__ == "__main__":
  main()
