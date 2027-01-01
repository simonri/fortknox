"""Record the salary run lifecycle and payment file operations from Accounted (agent.api.09 part 3, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api09_part3.py     # writes tests/parity/agent/api09_part3_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
SEND, REVERT, UNAPPROVE, ATTACH = STAGING = [f"salary-runs.{verb}" for verb in ("send-payslips", "revert", "unapprove", "attach-expense-claims")]
FILES = "salary-runs.payment-files.list"
IDS = [*STAGING, FILES]

RUN = {"salary_run_id": ID}

TITLES: list[list[Any]] = [
  *([SEND, {**RUN, **channel}] for channel in ({}, {"channel": "email"}, {"channel": "kivra"}, {"channel": "billo"})),
  *([op, RUN] for op in (REVERT, UNAPPROVE)),
  [ATTACH, {**RUN, "employee_id": OTHER}],
]

PARSED: list[list[Any]] = [
  *([op, body] for op in IDS for body in ({}, RUN, {**RUN, "unknown": 1}, {"salary_run_id": "x"}, {"salary_run_id": None})),
  *([SEND, {**RUN, "employee_ids": ids}] for ids in ([OTHER], [OTHER, OTHER], [], ["x"], [OTHER, "x", None], OTHER, None)),
  *([SEND, {**RUN, "channel": channel}] for channel in ("email", "kivra", "billo", "sms", "", None)),
  [SEND, {**RUN, "employee_ids": [OTHER], "channel": "kivra"}],
  *([ATTACH, {**RUN, "employee_id": employee}] for employee in (OTHER, "x", None)),
  *([FILES, {**RUN, "limit": limit}] for limit in (1, 100, 101, 0, -1, 2.5, "2", "", "x", True, None)),
  *([FILES, {**RUN, "cursor": cursor}] for cursor in ("abc", "", None, 1)),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api09_part3_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api09_part3_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("parse", "inputs", PARSED)
print(len(PARSED), "inputs")
