"""Record the SIE import's account parity fixtures from Accounted (PLAN 6.2; import_export.api.06).

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_accounts.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (src/lib/import/)                  | Python                                       |
| ------------------------------ | ------------------------------------- | -------------------------------------------- |
| build_sie_account_rows         | account-sync.ts buildSIEAccountRows   | api.sie.account_sync.build_sie_account_rows  |
| suggest_mappings               | account-mapper.ts suggestMappings     | api.sie.account_mapper.suggest_mappings      |
| report_values                  | reports' values, through the oracle   | api.reports                                  |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
TREATMENTS = [
  *("standard_25", "reduced_12", "reduced_6", "exempt", "reverse_charge_domestic", "reverse_charge_eu_goods", "reverse_charge_eu_services"),
  *("triangulation_eu_goods", "own_use", "export_goods", "export_services", "import_goods", "vmb", "oss", "rental_voluntary"),
  *(None, "banana"),
]
NAMES = ["", "Företagskonto", "Eget konto", "  Med blanksteg ", "Inköp varor 25% EU"]
ODD_NUMBERS = ["0099", "9100", "9999", "12345", "123", "", "1a30", "2640", "2641", "8999", "9000", "1000"]


def run(module: str, export: str, cases: list[list[Any]], out: str, tmp: Path, *options: str) -> None:
  fixture = tmp / f"{out}.json"
  fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), module, export, str(fixture), "--out", str(OUT / f"{out}.expected.json.gz"), *options]
  subprocess.run(command, check=True)


def mapping(rng: random.Random, source: str, target: str) -> dict[str, Any]:
  base = {"sourceAccount": source, "targetAccount": target, "sourceName": rng.choice(NAMES), "targetName": rng.choice(NAMES)}
  base |= {"confidence": 1, "matchType": "exact", "isOverride": False}
  if rng.random() < 0.02:
    base |= {"vatTreatmentReviewed": rng.random() < 0.8, "defaultVatTreatment": rng.choice(TREATMENTS), "defaultVatRate": rng.choice([None, 0, 0.06, 0.25])}
  return base


def account_rows(rng: random.Random) -> list[list[Any]]:
  every = [str(number) for number in range(1000, 9000)]
  whole = [
    ["company", "user", [mapping(rng, number, number) | {"vatTreatmentReviewed": False} for number in every[at : at + 400]]] for at in range(0, 8000, 400)
  ]
  each_treatment = [
    ["company", "user", [mapping(rng, number, number) | {"vatTreatmentReviewed": True, "defaultVatTreatment": treatment, "defaultVatRate": rate}]]
    for number in ("1930", "2611", "3001", "3990", "4056", "5010", "6540", "7010", "8310")
    for treatment in TREATMENTS
    for rate in (None, 0.12)
  ]
  mixed = [["company", "user", [mapping(rng, *rng.choices(every[:60] + [""], k=2)) for _ in range(rng.randint(0, 40))]] for _ in range(300)]
  return whole + each_treatment + mixed


def suggestions(rng: random.Random) -> list[list[Any]]:
  cases = []
  for _ in range(500):
    pool = [str(rng.randint(1000, 9999)) for _ in range(30)] + ODD_NUMBERS
    chart = [{"account_number": number, "account_name": rng.choice(NAMES)} for number in rng.sample(pool, rng.randint(0, 25))]
    source = [{"number": number, "name": rng.choice(NAMES)} for number in rng.sample(pool, rng.randint(0, 25))]
    saved = [
      {
        "source_account": number,
        "source_name": rng.choice([None, *NAMES]),
        "target_account": rng.choice(pool),
        "confidence": rng.choice([0.5, 1]),
        "match_type": "manual",
      }
      for number in rng.choices(pool, k=rng.randint(0, 6))
    ]
    cases.append([source, chart, saved])
  return cases


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as directory:
    run("src/lib/import/account-sync.ts", "buildSIEAccountRows", account_rows(rng), "build_sie_account_rows", Path(directory))
    run("src/lib/import/account-mapper.ts", "suggestMappings", suggestions(rng), "suggest_mappings", Path(directory))
    run("parity:import_export_report_values_oracle.ts", "reportValues", [[]], "report_values", Path(directory), "--conditions", "react-server")


if __name__ == "__main__":
  main()
