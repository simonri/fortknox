"""Record the parity fixtures of the dimensions an SIE file mentions from Accounted (PLAN 6.2; import_export.api.09).

  docs/port/tools/parity/setup.sh                                            # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_sie_dimensions.py   # writes the two fixtures

| Fixture (under import_export/) | TS                                                         | Python                                    |
| ------------------------------ | ---------------------------------------------------------- | ----------------------------------------- |
| collect_sie_dimension_usage    | src/lib/import/sie-dimensions.ts over parseSIEFile's files | api.sie.dimensions                        |
| sie_reserved_dimensions        | src/lib/reports/sie-export.ts SIE_RESERVED_DIMENSIONS      | api.reports.service (owner value)         |

Deterministic: a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
ORACLE = HERE / "import_export_sie_dimensions_oracle.ts"
NUMBERS = [1, 2, 6, 7, 8, 9, 10, 5, 20, 25, 42]
CODES = ["KS01", "P001", "p001", "Ö", "10", "X" * 40, "X" * 41, "𝄞" * 21, "a b"]


def _quoted(value: str) -> str:
  return f'"{value}"'


def _file(rng: random.Random) -> str:
  lines = ["#FLAGGA 0", "#SIETYP 4", "#RAR 0 20260101 20261231", '#KONTO 5010 "Lokalhyra"', '#KONTO 1930 "Företagskonto"']
  for number in rng.choices(NUMBERS, k=rng.randint(0, 7)):
    name = rng.choice(["Mina projekt", "Avdelning", "Team", ""])
    lines.append(rng.choice([f"#DIM {number} {_quoted(name)}", f"#UNDERDIM {number} {_quoted(name)} {rng.choice(NUMBERS)}"]))
  for _ in range(rng.randint(0, 6)):
    code = rng.choice(CODES)
    lines.append(f"#OBJEKT {rng.choice(NUMBERS)} {_quoted(code)} {_quoted(rng.choice(['Butiken', 'Villa Almgren', '', code]))}")
  for tag in ("#OIB", "#OUB"):
    for _ in range(rng.randint(0, 2)):
      lines.append(f"{tag} 0 1930 {{{rng.choice(NUMBERS)} {_quoted(rng.choice(CODES))}}} 100.00")
  for number in range(1, rng.randint(1, 4)):
    objects = " ".join(f"{dim} {_quoted(rng.choice(CODES))}" for dim in rng.sample(NUMBERS, rng.randint(0, 3)))
    lines += [f'#VER A {number} 20260115 "Hyra"', "{", f"#TRANS 5010 {{{objects}}} 100.00", "#TRANS 1930 {} -100.00", "}"]
  return "\n".join(lines)


def _record(export: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as folder:
    fixture = Path(folder) / f"{name}.json"
    fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(HERE / "run.mjs"), str(ORACLE), export, str(fixture), "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(20261228)
  _record("usage", [[_file(rng)] for _ in range(400)], "collect_sie_dimension_usage")
  _record("reserved", [[]], "sie_reserved_dimensions")


if __name__ == "__main__":
  main()
