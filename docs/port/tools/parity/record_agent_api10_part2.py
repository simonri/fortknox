"""Record the skattekonto file and Skatteverket helper operations and the session route parity manifest from Accounted (agent.api.10
part 2, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api10_part2.py     # writes tests/parity/agent/api10_part2_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

FILE, HU, IU, SYNC = IDS = [
  "imports.skattekonto-file",
  "skatteverket.agi-validate-huvuduppgift",
  "skatteverket.agi-validate-individuppgift",
  "skattekonto.sync",
]

SENT = {"filename": "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv", "content_base64": "U2thdHRla29udG8="}
HUVUD = {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaSkatteavdr": 8200}
INDIVID = {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "betalningsmottagarId": "198001019999", "specifikationsnummer": 1}
VAXA = {**INDIVID, "redovisningsPeriod": "202512"}

PARSED: list[list[Any]] = [
  *([op, body] for op in IDS for body in ({}, None, [], "x", SENT, HUVUD, INDIVID, {**SENT, "unknown": 1})),
  *([FILE, {**SENT, "filename": name}] for name in ("", "   ", "  a.skv  ", "x" * 255, "x" * 256, None, 1)),
  *(
    [FILE, {**SENT, "content_base64": content}]
    for content in ("", "abc", "abcd", "ab==", "ab===", "ab\r\ncd==\n", "ab==  ", "a b c d", "åäöå", "ab-_", "=abc", "ab=cd", "abcd\u00a0", None, 1)
  ),
  *([FILE, {**SENT, key: value}] for key in ("confirm_org_number_mismatch", "confirm_sum_mismatch") for value in (True, False, "true", None)),
  *([HU, {**HUVUD, "redovisningsPeriod": period}] for period in ("201807", "201806", "2026", "", None, 202609)),
  *([HU, {**HUVUD, "agRegistreradId": ident}] for ident in ("5560000167", "16556000016a", None)),
  *([HU, {**HUVUD, key: value}] for key in ("summaSkatteavdr", "summaArbAvgSlf") for value in (0, -1, 1.5, 9_999_999_999, 10_000_000_000, "1", None)),
  *([IU, {**INDIVID, key: True}] for key in ("vaxaStod", "forstaAnstalld", "borttag")),
  *([IU, {**VAXA, key: True}] for key in ("vaxaStod", "forstaAnstalld")),
  [IU, {**VAXA, "vaxaStod": True, "forstaAnstalld": True}],
  *([IU, {**INDIVID, "specifikationsnummer": number}] for number in (0, 999_999_999, 1_000_000_000, 1.5, None)),
  [IU, {**INDIVID, "kontantErsattningUlagAG": 35000, "avdrPrelSkatt": 8200}],
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api10_part2_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api10_part2_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("parse", "inputs", PARSED)
record("routeParity", "route_parity", [[]])
print(len(PARSED), "inputs")
