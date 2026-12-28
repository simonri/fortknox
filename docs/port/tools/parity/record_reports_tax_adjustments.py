"""Records tax-adjustments.ts (reports.api.14) against Node (reports_tax_adjustments_oracle.ts):

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_tax_adjustments.py   # writes tax_adjustment_accounts and tax_adjustments

Every case comes from a seeded generator, so a re-record against the same Accounted commit reproduces the files.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports"
rng = random.Random(20261228)

FORMS = ["aktiebolag", "enskild_firma", "handelsbolag", "ekonomisk_forening", "ideell_forening", "bostadsrattsforening", None]
ACCOUNTS = "3001 3901 5010 5982 6072 6342 6392 6982 6992 7321 7622 7623 7632 8010 8012 8070 8080 8110 8210 8212 8254 8271 8281 8314 8370 8380 8423".split()
MANUAL = {
  "manual:non_deductible_expenses": "non_deductible_expense",
  "manual:non_taxable_income": "non_taxable_income",
  "manual:deficit_carryforward": "deficit_carryforward",
}


def amount() -> float:
  return rng.choice([rng.randint(1, 9_000_000) / 100, float(rng.randint(1, 900_000))])


def balance(account: str) -> dict[str, Any]:
  debit, credit = rng.choice([(amount(), 0), (0, amount()), (amount(), amount()), (0, 0)])
  return {"account_number": account, "closing_debit": debit, "closing_credit": credit}


def saved(key: str, typed: float) -> dict[str, Any]:
  detected = key.startswith("account:")
  return {
    "source_key": key,
    "adjustment_type": MANUAL.get(key, "non_deductible_expense"),
    "source": "detected" if detected else "manual",
    "description": "Sparad",
    "account_number": key.removeprefix("account:") if detected else None,
    "amount": typed,
    "included": rng.random() < 0.5,
  }


def case() -> list[Any]:
  register = rng.choice([None, 0, amount()])
  keys = [key for key in (*MANUAL, *(f"account:{a}" for a in ACCOUNTS)) if rng.random() < 0.4]
  # A saved deficit is at times the register's own figure, which is no override.
  rows = [
    saved(key, register if key.endswith("deficit_carryforward") and register is not None and rng.random() < 0.4 else rng.choice([0, amount()])) for key in keys
  ]
  return [rng.choice(FORMS), [balance(a) for a in ACCOUNTS if rng.random() < 0.6], rows, register]


def record(function: str, cases: list[list[Any]], name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
    oracle = "parity:reports_tax_adjustments_oracle.ts"
    subprocess.run(["node", str(HERE / "run.mjs"), oracle, function, str(inputs), "--out", str(OUT / name)], check=True)


def main() -> None:
  record("accounts", [[form] for form in FORMS], "tax_adjustment_accounts.expected.json.gz")
  record("adjustments", [case() for _ in range(300)], "tax_adjustments.expected.json.gz")


if __name__ == "__main__":
  main()
