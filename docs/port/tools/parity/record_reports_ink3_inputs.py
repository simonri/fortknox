"""Records what a company may enter for the INK3 underlag and the underlag's sections (reports.api.10) against Node
(reports_ink3_inputs_oracle.ts):

  docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_ink3_inputs.py # writes ink3_inputs and ink3_layout.expected.json.gz

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the file.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
OUT = REPO / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261228)
CODES = [field["code"] for field in json.loads((REPO / "services/api/src/api/reports/ink3/field_table_2026P4.json").read_text())["fields"]]

VALUES = [0, 1, 100, 101, -1, 12_000, 999_999_999_999, -999_999_999_999, True, True, False, "Kulturarv", "a" * 36, " ", "", "\U0001f3db" * 18]
REFUSED = [10.5, 1_000_000_000_000, -1_000_000_000_000, 2**53, "a" * 37, None, [1], {"value": 1}]


def overrides(refused: float) -> dict[str, Any]:
  codes = rng.sample(CODES, rng.randint(0, 6)) + rng.sample(["8040", "8041", "8044", "8045", "8695", "9999", "0123"], rng.randint(0, 3))
  if rng.random() < refused:
    codes.append(rng.choice(["867", "86710", "abcd", "8671\n", ""]))
  rng.shuffle(codes)
  return {code: rng.choice(REFUSED if rng.random() < refused else VALUES) for code in codes}


def treatments(refused: float) -> dict[str, Any]:
  accounts = rng.sample(["3010", "3901", "4010", "5010", "8999"], rng.randint(0, 3))
  if rng.random() < refused:
    accounts.append(rng.choice(["1930", "301", "9010", "30100"]))
  return {account: rng.choice(["partly", 1, None] if rng.random() < refused else ["exempt", "taxable", "shared"]) for account in accounts}


def body(refused: float) -> Any:
  asked = {"allmannyttig": rng.choice([True, False, None]), "account_treatments": treatments(refused), "field_overrides": overrides(refused)}
  if rng.random() < refused / 2:
    asked["allmannyttig"] = rng.choice(["ja", 1])
  if rng.random() < refused / 2:
    del asked[rng.choice(list(asked))]
  if rng.random() < refused / 2:
    asked["updated_by"] = "någon"
  return asked


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case} for case in cases]}))
    subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_ink3_inputs_oracle.ts", function, str(inputs), "--out", str(OUT / name)], check=True)


def main() -> None:
  many = {"allmannyttig": True, "account_treatments": {str(n): "exempt" for n in range(3000, 5001)}, "field_overrides": {str(n): 1 for n in range(8000, 8301)}}
  bodies = [None, [], {}, many, *(body(0) for _ in range(500)), *(body(0.3) for _ in range(500))]
  record("ink3Inputs", [[each] for each in bodies], "ink3_inputs.expected.json.gz")
  record("ink3Layout", [[]], "ink3_layout.expected.json.gz")


if __name__ == "__main__":
  main()
