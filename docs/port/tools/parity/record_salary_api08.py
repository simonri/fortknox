"""Record the salary.api.08 parity fixtures from Accounted (PLAN §6.2): the tax column a birth year decides and the
named column options.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api08.py          # writes the *.expected.json.gz files

| Fixture (under salary/)                  | TS                                                   | Python                                          |
| ---------------------------------------- | ---------------------------------------------------- | ----------------------------------------------- |
| derive_tax_column.expected.json.gz       | src/lib/salary/tax-column.ts#deriveTaxColumn         | api.salary.tax_column.derive_tax_column         |
| get_tax_column_option.expected.json.gz   | src/lib/salary/tax-column.ts#getTaxColumnOption      | api.salary.tax_column.get_tax_column_option     |

The derive grid covers full, masked, dashed and short personnummer, samordningsnummer days, implausible birth years
and the 66-year boundary across income years. The option grid is every column value and a few that are not. The
inputs are seeded, so a re-record reproduces the files.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
SALARY = HERE.parents[3] / "services/api/src/api/tests/parity/salary"
SEED = 20261123


def derive_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [
    ["199003151234", 2026],
    ["196006151234", 2026],
    ["195906151234", 2026],
    ["195906151234", 2025],
    ["194001011234", 2026],
    ["19900315-XXXX", 2026],
    ["19900315-1234", 2026],
    ["", 2026],
    ["1990", 2026],
    ["199003", 2026],
    ["1990031", 2026],
    ["19900315", 2026],
    ["180003151234", 2026],
    ["203003151234", 2026],
    ["000003151234", 2026],
    ["199003751234", 2026],
    ["9003151234", 2026],
    ["abc19900315", 2026],
  ]
  while len(out) < n:
    year = rng.choice([2024, 2025, 2026, 2027, rng.randint(1950, 2100)])
    birth = rng.choice([year - 66, year - 65, year - 67, rng.randint(1880, 2110)])
    day = rng.choice([rng.randint(1, 28), rng.randint(61, 88)])
    digits = f"{birth:04d}{rng.randint(1, 12):02d}{day:02d}{rng.randint(0, 9999):04d}"
    shape = rng.random()
    if shape < 0.2:
      digits = f"{digits[:8]}-XXXX"
    elif shape < 0.35:
      digits = f"{digits[:8]}-{digits[8:]}"
    elif shape < 0.45:
      digits = digits[: rng.randint(0, 11)]
    out.append([digits, year])
  return out


def option_cases() -> list[list[object]]:
  return [[v] for v in (-1, 0, 1, 2, 3, 4, 5, 6, 7, 99)]


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/salary/tax-column.ts", "deriveTaxColumn", derive_cases(rng, 1_000), SALARY / "derive_tax_column.expected.json.gz", t)
    record("src/lib/salary/tax-column.ts", "getTaxColumnOption", option_cases(), SALARY / "get_tax_column_option.expected.json.gz", t)


if __name__ == "__main__":
  main()
