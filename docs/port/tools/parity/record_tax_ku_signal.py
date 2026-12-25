"""Record the tax.api.04 parity fixture from Accounted (PLAN §6.2): the kontrolluppgift signal.

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tax_ku_signal.py      # writes tax/ku_signal.expected.json.gz

src/lib/tax/ku-signal.ts' kuSignalTriggers over seeded ledgers: loan, interest, dividend and other accounts in verifikat of one
to four lines over three years, amounts in öre around the 100 kr floor, reversals, and excluded bokslutsverifikat. The inputs
are seeded, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/tax/ku_signal.expected.json.gz"
ACCOUNTS = [*("2393", "2893") * 3, "2898", "1930", "2390", *("8399", "8400", "8410", "8421", "8422", "8423", "8424", "8429", "8430")]


def ledger(rng: random.Random) -> list[Any]:
  lines, ids = [], [f"v{n}" for n in range(rng.randint(0, 9))]
  for entry in ids:
    date = f"{rng.choice([2024, 2025, 2026])}-{rng.randint(1, 12):02}-28"
    for _ in range(rng.randint(1, 4)):
      amount = rng.choice([rng.randint(1, 6000), 3333, 5000, 9999, 10000, rng.randint(1, 10_000_000)]) / 100
      debit = rng.random() < 0.7
      lines.append(
        {
          "journal_entry_id": entry,
          "account_number": rng.choice(ACCOUNTS),
          "debit_amount": amount if debit else 0,
          "credit_amount": 0 if debit else amount,
          "entry_date": date,
        }
      )
  rng.shuffle(lines)
  return [lines, {"$set": [entry for entry in ids if rng.random() < 0.1]}]


def main() -> None:
  rng = random.Random(20261224)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": ledger(rng)} for _ in range(2000)]}))
    command = ["node", str(HERE / "run.mjs"), "src/lib/tax/ku-signal.ts", "kuSignalTriggers", str(inputs), "--out", str(OUT)]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
