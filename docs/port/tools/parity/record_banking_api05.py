"""Re-record banking.api.05's parity fixtures from Accounted (PLAN §6.2: the Enable Banking sync's stored dedup key).

  docs/port/tools/parity/setup.sh                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_api05.py

Covers src/lib/transactions/external-id.ts' amountToOre and buildStableExternalIds (ported early by banking.api.05):
`Math.round(Number(x) * 100)` in doubles over half-öre products (1.005, 2.675, 19.995, 0.1 + 0.2), negative zero,
numeric strings as PostgREST sends them (' 12.50 ', '1e3', '', 'abc'), and seeded batches of same-day, same-amount
transactions for the occurrence index. Seeded: a re-record against the same Accounted commit is byte-identical.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
EXTERNAL_ID = "src/lib/transactions/external-id.ts"
SEED = 20261119

AMOUNTS: list[object] = [
  0,
  -0.004,
  -0.005,
  0.005,
  0.015,
  1.005,
  2.675,
  19.995,
  0.30000000000000004,
  1234.5,
  -250,
  -125.5,
  1e-7,
  123456789.125,
  -999999999999.995,
  "1234.50",
  "-250.00",
  "100",
  " 12.50 ",
  "1e3",
  "",
  "abc",
  "-0",
  ".5",
  "0x10",
]


def _amount_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [[a] for a in AMOUNTS]
  for _ in range(1500):
    whole = rng.randrange(-100000, 100000)
    frac = rng.randrange(0, 1000)
    cases.append([float(f"{whole}.{frac:03d}")])
    cases.append([f"{whole}.{frac % 100:02d}"])
  return cases


def _batch_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  days = ["2024-06-15", "2024-06-16", "2026-04-07"]
  amounts: list[object] = [-250, -250.0, "-250.00", 1234.5, "1234.50", 1.005, 2.675, -0.004, 0, "abc"]
  for _ in range(300):
    batch = [{"date": rng.choice(days), "amount": rng.choice(amounts)} for _ in range(rng.randrange(0, 7))]
    cases.append(["eb", rng.choice(["acc", "SE4550000000058398257466", "uid-before-renewal"]), batch])
  return cases


def _record(module: str, export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  _record(EXTERNAL_ID, "amountToOre", _amount_cases(rng), "amount_to_ore.expected.json.gz")
  _record(EXTERNAL_ID, "buildStableExternalIds", _batch_cases(rng), "build_stable_external_ids.expected.json.gz")


if __name__ == "__main__":
  main()
