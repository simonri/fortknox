"""Record the opening balance and Peppol operations from Accounted (agent.api.09 part 1, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api09_part1.py     # writes tests/parity/agent/api09_part1_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
SET, CORRECT, PREVIEW, SPLIT = (f"opening-balances.{verb}" for verb in ("set-manual", "correct", "split-per-project-preview", "split-per-project"))
READINESS, SEND, DELIVERIES = (f"invoices.{verb}" for verb in ("peppol-readiness", "send-peppol", "peppol-deliveries"))
REGISTRATION, REGISTER, ACCESS = (f"peppol.{verb}" for verb in ("get-registration", "register", "request-access"))
YEARS = [SET, CORRECT, PREVIEW, SPLIT]
INVOICES = [READINESS, SEND, DELIVERIES]
IDS = [*YEARS, *INVOICES, REGISTRATION, REGISTER, ACCESS]
STAGING = [SET, CORRECT, SPLIT, SEND, REGISTER, ACCESS]
YEAR = {"fiscal_period_id": ID}

STAGED: list[list[Any]] = [
  *([op, {}, {}] for op in STAGING),
  *(
    [SPLIT, input_, preview]
    for input_ in (YEAR, {**YEAR, "expected_fingerprint": "old"})
    for preview in ({"fingerprint": "3f9a"}, {"fingerprint": ""}, {"fingerprint": None}, {"fingerprint": 1}, {})
  ),
]

BANK: dict[str, Any] = {"account_number": "1930", "amount": 100.5}
EQUITY: dict[str, Any] = {"account_number": "2081", "debit_amount": 0, "credit_amount": 100.5}
LINES: list[Any] = [
  {"account_number": "1930"},
  {"account_number": "193", "amount": 1},
  {"account_number": 1930, "amount": 1},
  {"amount": 1},
  {"account_number": "1930", "amount": 1, "debit_amount": 1},
  {"account_number": "1930", "amount": 1, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 1, "credit_amount": 2},
  {"account_number": "1930", "debit_amount": 1, "credit_amount": 2, "amount": 3},
  {"account_number": "1930", "debit_amount": 1.005},
  {"account_number": "1930", "credit_amount": 0},
  {"account_number": "1930", "debit_amount": -1},
  {"account_number": "1930", "debit_amount": -1, "credit_amount": -1, "amount": 1},
  {"account_number": "1930", "debit_amount": None},
  {"account_number": "1930", "amount": None},
  {"account_number": "1930", "amount": "1"},
  {"account_number": "1930", "amount": -0.004, "unknown": 1},
  {"account_number": "3001", "amount": 1},
  {},
  None,
  "1930",
]
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *([op, {"unknown": 1}] for op in IDS),
  *([op, {"fiscal_period_id": period}] for op in YEARS for period in (ID, "x", None)),
  *([op, {"invoice_id": invoice}] for op in INVOICES for invoice in (ID, "x", None)),
  *([op, {**YEAR, "lines": lines}] for op in (SET, CORRECT) for lines in ([], [BANK], [BANK, EQUITY], None, "x", [BANK, EQUITY] * 500, [BANK] * 1001)),
  *([SET, {**YEAR, "lines": [BANK, line]}] for line in LINES),
  *([CORRECT, {**YEAR, "lines": [BANK, EQUITY], "cascade": cascade}] for cascade in (True, False, None, "true")),
  *([SPLIT, {**YEAR, "expected_fingerprint": given}] for given in ("3f9a", "", "x" * 64, "x" * 65, None, 1)),
  *([ACCESS, {"note": note}] for note in (" Vi fakturerar kommuner. ", "  ", "x" * 1800, " " + "x" * 1800, "x" * 1801, None, 1)),
  *([ACCESS, {"wants_receiving": wants}] for wants in (True, False, None, "true")),
  [ACCESS, {"note": "x", "wants_receiving": True, "unknown": 1}],
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api09_part1_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api09_part1_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", [[op, {}] for op in STAGING])
record("staged", "staged", STAGED)
record("parse", "inputs", PARSED)
print(len(PARSED), "inputs")
