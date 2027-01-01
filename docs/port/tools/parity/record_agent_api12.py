"""Record inbox-items.set-purchase-category from Accounted (ported early by agent.api.12, PLAN §6.2).

docs/port/tools/parity/setup.sh                      # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api12.py # writes tests/parity/agent/api12_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ITEM = {"inbox_item_id": "22222222-2222-4222-8222-222222222222"}
SUPPLIER = "33333333-3333-4333-8333-333333333333"
CODED = {**ITEM, "code": "expense.software.saas"}

STAGED: list[list[Any]] = [
  [input_, preview]
  for input_ in (CODED, {**CODED, "every_time": True}, {**CODED, "every_time": False}, {**ITEM, "code": None}, {**ITEM, "code": None, "every_time": True})
  for preview in ({}, {"supplier_name": "Anthropic"}, {"supplier_name": ""}, {"supplier_name": None}, {"supplier_id": SUPPLIER}, {"supplier_id": None})
]

PARSED: list[list[Any]] = [
  [body]
  for body in (
    {},
    ITEM,
    CODED,
    {**ITEM, "code": None},
    {**ITEM, "code": "not.a.code"},
    {"inbox_item_id": "x", "code": None},
    *({**CODED, "every_time": value} for value in (True, False, "true", None)),
    *({**CODED, "expected_supplier_id": value} for value in (SUPPLIER, "x", None)),
    {**CODED, "unknown": 1},
  )
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api12_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api12_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("shape", "shape", [[]])
record("inputFields", "input_fields", [[]])
record("staged", "staged", STAGED)
record("parse", "inputs", PARSED)
