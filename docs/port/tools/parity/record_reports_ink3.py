#!/usr/bin/env python3
"""Records the INK3 underlag (reports.api.04) against Node (reports_ink3_oracle.ts):

  docs/port/tools/parity/setup.sh              # once
  docs/port/tools/parity/record_reports_ink3.py

| Fixture (under reports/) | TS (parity:reports_ink3_oracle.ts) | Python (api.reports.ink3)                  |
| ------------------------ | ---------------------------------- | ------------------------------------------ |
| ink3_tables              | tables                             | account_mapping, layout, field_table       |
| ink3_empty               | empty                              | engine.compute_ink3_underlag, no books     |
| ink3_underlag            | compute                            | engine.compute_ink3_underlag               |

The seed is fixed, so a re-record reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"

# Every kind of target: plain boxes, the net pairs, the sign rules' accounts, 899x, and accounts without a box.
SHEET = ("1210", "1510", "1630", "1650", "1930", "2010", "2068", "2069", "2125", "2350", "2440", "2510", "2518", "2611", "2641", "2650", "2990")
RESULT = (
  "3010", "3740", "3901", "3985", "3990", "4010", "5010", "6110", "6991", "7010", "7700", "7740", "7832", "8012", "8020", "8210", "8250", "8310",
  "8370", "8410", "8810", "8811", "8819", "8820", "8850", "8860", "8910", "8999",
)  # fmt: skip
TREATMENTS = ("exempt", "taxable", "shared")


def amount(rng: random.Random) -> float:
  return rng.choice((0, 0.01, -0.01, 0.99, -1.5, rng.randint(-30_000_000, 30_000_000) / 100, float(rng.randint(-90_000, 90_000))))


def rows(balances: dict[str, float]) -> list[dict[str, Any]]:
  return [
    {
      "account_number": account,
      "account_name": "" if account == "6991" else f"Konto å {account}",
      "account_class": int(account[0]),
      "opening_debit": 0,
      "opening_credit": 0,
      "period_debit": 0,
      "period_credit": 0,
      "closing_debit": max(balance, 0),
      "closing_credit": max(-balance, 0),
    }
    for account, balance in balances.items()
  ]


def overrides(rng: random.Random, fields: list[dict[str, Any]]) -> dict[str, Any]:
  chosen: dict[str, Any] = {}
  for field in rng.sample(fields, rng.randint(0, 12)):
    match field["datatyp"]:
      case "Str_X":
        chosen[field["code"]] = rng.random() < 0.8
      case "Str_36":
        chosen[field["code"]] = rng.choice(("Kulturarv", " ", "Å & ö"))
      case "Numeriskt_N":
        chosen[field["code"]] = rng.randint(0, 100)
      case _:
        chosen[field["code"]] = rng.choice((0, rng.randint(0, 90_000), -rng.randint(0, 5_000)))
  if rng.random() < 0.1:
    chosen["9999"] = 1
  if rng.random() < 0.1:
    chosen |= {"8040": True, "8041": True}
  return chosen


def year(rng: random.Random, fields: list[dict[str, Any]]) -> dict[str, Any]:
  """A year whose books tie out before the resultatavslut, closed in whole, in part or not at all."""
  if rng.random() < 0.03:
    pre: dict[str, float] = {}
  else:
    pre = {account: amount(rng) for account in (*rng.sample(SHEET, rng.randint(1, 9)), *rng.sample(RESULT, rng.randint(0, 14)))}
    pre["1930"] = round(pre.get("1930", 0) - sum(pre.values()), 2)
  closed = dict(pre)
  moved = rng.choice(("all", "all", "all", "some", "none"))
  for account in [a for a in pre if a[0] in "345678" and (moved == "all" or (moved == "some" and rng.random() < 0.5))]:
    closed["2069"] = round(closed.get("2069", 0) + closed.pop(account), 2)
  if rng.random() < 0.1:
    closed["2069"] = round(closed.get("2069", 0) + 1_000, 2)
  fonder = []
  for cohort in rng.sample(range(2019, 2027), rng.choice((0, 0, 1, 3))):
    opening = rng.choice((0, float(rng.randint(1, 500_000)), rng.randint(1, 9_000_000) / 100))
    balance = rng.choice((opening, opening, 0, 40_000))
    fonder.append(
      {"account_number": f"212{cohort % 10}", "cohort_year": cohort, "balance": balance, "opening_balance": opening, "must_return_this_year": False}
    )
  treated = [a for a in RESULT if rng.random() < rng.choice((0.4, 1))]
  return {
    "inputs": {
      "allmannyttig": rng.choice((True, True, False, None)),
      "accountTreatments": {account: rng.choice(TREATMENTS) for account in treated},
      "fieldOverrides": overrides(rng, fields),
    },
    "closedRows": rows(closed),
    "preClosingRows": rows(pre),
    "closingAccount": "2069",
    "fonder": fonder,
    "closingYear": rng.choice((2024, 2025, 2026, 2026, 2031)),
    "isClosed": rng.random() < 0.8,
    "hasLinkedClosingEntry": rng.random() < 0.5,
  }


def main() -> None:
  rng = random.Random(20261226)
  table = HERE.parents[3] / "services/api/src/api/reports/ink3/field_table_2026P4.json"
  fields = json.loads(table.read_text())["fields"]
  with tempfile.TemporaryDirectory() as directory:
    years = [[year(rng, fields)] for _ in range(200)]
    for name, export, args in (("ink3_tables", "tables", [[]]), ("ink3_empty", "empty", [[]]), ("ink3_underlag", "compute", years)):
      inputs = Path(directory) / f"{name}.json"
      inputs.write_text(json.dumps({"cases": [{"args": a} for a in args]}))
      out = OUT / f"{name}.expected.json.gz"
      subprocess.run(["node", str(HERE / "run.mjs"), "parity:reports_ink3_oracle.ts", export, str(inputs), "--out", str(out)], check=True)


if __name__ == "__main__":
  main()
