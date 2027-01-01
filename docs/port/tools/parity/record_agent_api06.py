"""Record the kontoplan operations and the accounting tasks from Accounted (agent.api.06, PLAN §6.2).

docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api06.py     # writes tests/parity/agent/operation_*.expected.json.gz and accounting_tasks"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

IDS = ["accounts.create", "accounts.update", "accounts.delete", "accounts.activate", "accounts.deactivate", "accounts.oss-countries"]
MANY = [str(number) for number in range(5000, 5060)]

TITLES: list[list[Any]] = [
  ["accounts.create", {"account_number": "5410"}],
  ["accounts.create", {"account_number": "5410", "account_name": "  Verktyg "}],
  ["accounts.create", {"account_number": "5410", "account_name": "  "}],
  ["accounts.create", {"account_number": "5999"}],
  ["accounts.update", {"account_number": "5410", "is_active": False}],
  ["accounts.delete", {"account_number": "5410"}],
  *([op, {"account_numbers": numbers}] for op in ("accounts.activate", "accounts.deactivate") for numbers in (["5410"], ["5410", "6570"], MANY)),
  *(["accounts.oss-countries", {"accounts": [{"account_number": n, "country": "DE"} for n in numbers]}] for numbers in (["3107"], MANY[:8], MANY[:9])),
]

OPTIONAL: list[dict[str, Any]] = [
  {},
  *({"default_vat_rate": rate} for rate in (0, 0.06, 0.12, 0.25, None, 25, 0.1, "0.25", True)),
  *({"default_vat_treatment": treatment} for treatment in ("oss", None, "standard_25", "nope", 3)),
  *({"vat_box": box} for box in ("10", "48", None, "49", 10)),
  *({key: value} for key in ("account_name", "description", "default_vat_code", "sru_code") for value in ("", "text", None, 7)),
]
NUMBERS: list[Any] = [["5410"], [], ["5410", ""], ["12345678901"], [5410], "5410", None, ["5410"] * 2001]
PARSED: list[list[Any]] = [
  *(["accounts.create", {"account_number": "5410", **fields}] for fields in OPTIONAL),
  *(["accounts.create", {"account_number": "5410", "account_type": kind}] for kind in ("asset", "untaxed_reserves", "cost", None)),
  *(["accounts.create", {"account_number": "5410", "normal_balance": side}] for side in ("debit", "credit", "both")),
  *([op, {"account_number": number}] for op in ("accounts.create", "accounts.update", "accounts.delete") for number in ("", "abc", 5410, None)),
  *([op, {}] for op in IDS),
  *([op, {"account_number": "5410", "unknown": 1}] for op in ("accounts.create", "accounts.update", "accounts.delete")),
  *(["accounts.update", {"account_number": "5410", **fields}] for fields in [*OPTIONAL, *({"is_active": v} for v in (True, False, None, "false"))]),
  *([op, {"account_numbers": numbers}] for op in ("accounts.activate", "accounts.deactivate") for numbers in NUMBERS),
  *(["accounts.deactivate", {"account_numbers": ["5410"], "include_used": used}] for used in (True, False, None, 1)),
  *(
    ["accounts.oss-countries", {"accounts": accounts}]
    for accounts in ([{"account_number": "3107", "country": "DE", "vat_rate": 19}], [{"account_number": "2617", "country": None}], [{"country": "DE"}], [])
  ),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    subprocess.run(
      ["node", str(HERE / "run.mjs"), "parity:agent_api06_oracle.ts", export, fixture.name, "--out", str(OUT / f"{name}.expected.json.gz")],
      check=True,
    )


record("ids", "operation_ids", [[]])
record("shape", "operation_shapes", [[op] for op in IDS])
record("inputFields", "operation_input_fields", [[op] for op in IDS])
record("title", "operation_titles", TITLES)
record("parse", "operation_inputs", PARSED)
record("accountingTasks", "accounting_tasks", [[]])
