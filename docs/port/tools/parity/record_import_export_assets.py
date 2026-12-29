"""Record the asset register mapping's parity fixture from Accounted (PLAN 6.2; import_export.api.03).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_assets.py  # writes import_export/map_fortnox_asset.expected.json.gz

The TS is import_export_assets_oracle.ts over import-assets.ts, the Python api.migration_providers.import_assets.
Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
STATUSES = """ACTIVE FULLY_DEPRECIATED SOLD Såld SÅLD SCRAPPED Utrangerad DELETED Raderad VOIDED CANCELLED Annullerad MAKULERAD
NOT_ACTIVE NotActive""".split() + ["not active", "Ej aktiv", "", None]
DATES = ["2024-03-01", "2026-05-28", "2024-01-31T00:00:00", "2028-02-29", "2023-12-31", "240301", "", None]
FINALS = ["2027-03-01", "2031-04-30", "2031-05-01", "2024-03-15", "2020-01-01", "2028-12-31", "31/12/2027", "", None]
VALUES = [30000, "30000", " 12500.50 ", "1e3", 1.005, 10.075, 99.995, 0, -5, "", "12 500", None, 3500000, "0x10"]
ACCOUNTS = [1010, 1019, 1099, 1100, 1110, 1145, 1150, 1159, 1165, 1210, 1220, "1229", 1240, "1250", 1280, 1300, 1930, 7811, "7832", 78, "", None]
NAMES = ["MacBook Pro", "  Skrivbord ", "", " ", None, "Å" * 199 + "😀x", "x" * 250]
NOTES = [None, "", "  ", " Köpt begagnad ", "Importerad från Fortnox (tillgång 99)."]
NUMBERS = ["A-1", "7", " 8 ", "", None, "x)y"]
TYPE_NUMBERS = ["1300", "1220", "INV", " 1300 ", "", None]
DESCRIPTIONS = ["Utveckling", "Inventarier", "UTVECKLING", "1220", "Äldre inventarier", "", None]
LABELS = ["1300 - Utveckling", "1300-utveckling", " 1300  -\u00a0Utveckling", "1300", "Utveckling", "INV - Inventarier", "äldre INVENTARIER", "1220", "x", "", None]


def draw(rng: random.Random, choices: dict[str, list[object]]) -> dict[str, object]:
  """An object with every key drawn from its choices, a tenth of them left out."""
  return {key: rng.choice(values) for key, values in choices.items() if rng.random() < 0.9}


def case(rng: random.Random) -> list[object]:
  asset = draw(
    rng,
    {
      "Number": NUMBERS,
      "Description": NAMES,
      "AcquisitionDate": DATES,
      "AcquisitionStart": DATES,
      "AcquisitionValue": VALUES,
      "DepreciationFinal": FINALS,
      "DepreciatedTo": DATES,
      "Status": STATUSES,
      "StatusId": STATUSES,
      "TypeId": [1, 2, 3, None, None, None],
      "Type": LABELS,
      "Notes": NOTES,
    },
  )
  types = [
    draw(
      rng,
      {
        "Id": [1, 2, 3, None],
        "Number": TYPE_NUMBERS,
        "Description": DESCRIPTIONS,
        "AccountAsset": ACCOUNTS,
        "AccountDepreciation": ACCOUNTS,
        "AccountValueLoss": ACCOUNTS,
      },
    )
    for _ in range(rng.randint(0, 4))
  ]
  return [asset, types]


def main() -> None:
  rng = random.Random(20261226)
  with tempfile.TemporaryDirectory() as directory:
    inputs = Path(directory) / "inputs.json"
    inputs.write_text(json.dumps({"cases": [{"args": case(rng)} for _ in range(4000)]}, ensure_ascii=False))
    out = OUT / "map_fortnox_asset.expected.json.gz"
    module = "parity:import_export_assets_oracle.ts"
    # The register service next to the mapper is server-only code.
    command = ["node", str(HERE / "run.mjs"), module, "asset", str(inputs), "--out", str(out), "--conditions", "react-server"]
    subprocess.run(command, check=True)


if __name__ == "__main__":
  main()
