"""Record the parity fixture of onboarding's ledger proposal from Accounted (PLAN 6.2; import_export.api.12).

  docs/port/tools/parity/setup.sh                                              # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_onboarding_ledgers.py  # writes import_export/onboarding_ledgers

| Fixture (under import_export/) | TS                                                             | Python                                                  |
| ------------------------------ | -------------------------------------------------------------- | ------------------------------------------------------- |
| onboarding_ledgers             | ledgerClaims, allocateLedgers of onboarding-books/ledger.ts    | api.sie.onboarding_ledgers ledger_claims, allocate_ledgers |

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
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/onboarding_ledgers.expected.json.gz"
ORACLE = HERE / "import_export_onboarding_ledgers_oracle.ts"

IBANS = [None, "SE4550000000058398257466", "se45 5000 0000 0583 9825 7466", "SE9912000000000000000001", ""]
CURRENCIES = ["SEK", "SEK", "SEK", "sek", "EUR", "USD", "gbp", "NOK"]
LEDGERS = [str(number) for number in range(1930, 1942)] + ["1910"]


def _row(rng: random.Random) -> dict[str, Any]:
  row: dict[str, Any] = {"ledger_account": rng.choice(LEDGERS), "bank_connection_id": rng.choice([None, None, "conn-old", "conn-new"])}
  for key, values in {"enabled": [True, True, False, None], "iban": IBANS, "currency": ["SEK", "SEK", "EUR"]}.items():
    if rng.random() < 0.8:
      row[key] = rng.choice(values)
  if rng.random() < 0.5:
    row["bank_connection"] = rng.choice([None, {"status": "active"}, {"status": "revoked"}, {}])
  return row


def _case(rng: random.Random) -> dict[str, Any]:
  ticked = [{"uid": f"a{index}", "currency": rng.choice(CURRENCIES), "iban": rng.choice(IBANS)} for index in range(rng.randint(0, 5))]
  picks = {account["uid"]: rng.choice([*LEDGERS, ""]) for account in ticked if rng.random() < 0.4}
  chart = rng.sample([str(number) for number in range(1930, 1960)], rng.choice([0, 0, 5, 30]))
  rows = [_row(rng) for _ in range(rng.randint(0, 6))]
  if rng.random() < 0.05:
    rows += [{"ledger_account": str(number), "bank_connection_id": None} for number in range(1930, 1960)]
  return {"args": [rows, ticked, picks, chart]}


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / "onboarding_ledgers.json"
    fixture.write_text(json.dumps({"cases": [_case(rng) for _ in range(2000)]}))
    env = {**os.environ, "TZ": "UTC"}
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), "proposal", str(fixture), "--out", str(OUT)], check=True, env=env)


if __name__ == "__main__":
  main()
