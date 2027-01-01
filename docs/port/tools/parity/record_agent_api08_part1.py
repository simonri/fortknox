"""Record the filing report and fiscal year operations from Accounted (agent.api.08 part 1, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api08_part1.py     # writes tests/parity/agent/api08_part1_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OF_A_YEAR = ("ink2", "ne-bilaga", "ink3", "kassaflodesanalys", "bokslutsbilagor")
REPORTS = (*OF_A_YEAR, "periodisk-sammanstallning", "behandlingshistorik", "kpi", "dimension-pnl", "dimension-cross", "dimension-cross-lines")
ON_ONE_YEAR = ("unlock", "close-external", "reopen-external", "delete")
IDS = [*(f"reports.{name}" for name in REPORTS), "audit-trail.list", *(f"fiscal-periods.{verb}" for verb in ("create", "update", *ON_ONE_YEAR))]

YEAR = {"fiscal_period_id": ID, "name": "2026", "period_start": "2026-01-01", "period_end": "2026-12-31", "locked_at": "2027-01-15T09:00:00Z"}
TITLES: list[list[Any]] = [
  ["fiscal-periods.create", {"name": "Räkenskapsår 2027"}],
  *([f"fiscal-periods.{verb}", {"fiscal_period_id": ID}, YEAR] for verb in ("update", *ON_ONE_YEAR)),
]

CREATE = {"name": " Räkenskapsår 2027 ", "period_start": "2027-01-01", "period_end": "2027-12-31"}
CROSS = {"period_id": ID, "dim_a": "1", "dim_b": "6"}
WINDOWS: list[dict[str, Any]] = [
  {"from_date": "2026-07-01", "to_date": "2026-09-30"},
  {"from_date": "2026-7-1"},
  {"to_date": None},
  {"to_date": "2026-09-30\n"},
]
CROSSED: list[dict[str, Any]] = [
  {},
  {"dim_b": "1"},
  {"dim_a": "0", "dim_b": "0"},
  {"dim_b": "12345"},
  {"dim_a": 1},
  {"account_from": "3000", "account_to": "3999"},
  {"account_from": "3000"},
  {"account_to": "3999"},
  {"account_from": "300", "account_to": 3999},
  {"dim_b": "1", "account_from": "3000"},
  *WINDOWS,
]
LINES: list[dict[str, Any]] = [
  {"code_a": "NORR", "code_b": "WEB"},
  {"code_a": "", "code_b": None},
  {"after_date": "2026-03-02", "after_voucher": "12", "after_line": ID},
  *({"after_voucher": voucher} for voucher in (0, -1, 1.5, "x", "")),
  {"after_line": "x"},
  *({"limit": limit} for limit in (0, 1, "1000", 1001, 1.5, "abc", None, True)),
  {"dim_b": "1", "limit": 0},
]
AUDIT: list[dict[str, Any]] = [
  {},
  *({"action": action} for action in ("COMMIT", "LOCK_PERIOD", "COMMITTED_AT_OVERRIDE", "GUARD_BYPASSED", "commit", None)),
  {"table_name": "journal_entries", "record_id": "x", "cursor": ""},
  {"table_name": "", "record_id": ""},
  *({"limit": limit} for limit in (0, "1", 200, 201, 1.5, "abc")),
  *WINDOWS,
]
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *([f"reports.{name}", {"period_id": period}] for name in OF_A_YEAR for period in (ID, "x", None)),
  *(
    ["reports.periodisk-sammanstallning", {"period_type": kind, "year": year, "period": period}]
    for kind, year, period in (
      ("monthly", "2026", "12"),
      ("monthly", 2026, 13),
      ("quarterly", 2026, 4),
      ("quarterly", 2026, 5),
      ("quarterly", 1999, 5),
      ("quarterly", 2101, 0),
      ("yearly", 2026, 5),
      ("monthly", "x", 1.5),
      ("quarterly", None, 5),
    )
  ),
  *(["reports.behandlingshistorik", {"period_id": ID, **body}] for body in WINDOWS),
  *(["reports.behandlingshistorik", {"period_id": ID, "category": category}] for category in ("verifikation", "beslut", "lås", "", None)),
  *(
    ["reports.kpi", {"period_id": ID, **body}]
    for body in ({}, {"dim_no": "6", "dim_code": "P001"}, {"dim_no": "6"}, {"dim_code": "P001"}, {"dim_no": "06", "dim_code": ""}, {"dim_no": "x"}, {"dim_no": "6\n"})
  ),
  *(["reports.dimension-pnl", {"period_id": ID, **body}] for body in ({}, {"dim_no": "1"}, {"dim_no": "0"}, {"dim_no": 6}, {"dim_no": None}, *WINDOWS)),
  *([op, {**CROSS, **body}] for op in ("reports.dimension-cross", "reports.dimension-cross-lines") for body in CROSSED),
  *(["reports.dimension-cross-lines", {**CROSS, **body}] for body in LINES),
  *(["audit-trail.list", body] for body in AUDIT),
  *(
    ["fiscal-periods.create", {**CREATE, **body}]
    for body in (
      {},
      {"name": "  "},
      {"name": "x" * 100},
      {"name": " " + "x" * 101},
      {"name": None},
      {"period_end": "2027-01-01"},
      {"period_end": "2026-12-31"},
      {"period_end": "2027-12"},
      {"name": "", "period_end": "2026-12-31"},
      {"unknown": 1},
    )
  ),
  *(
    ["fiscal-periods.update", {"fiscal_period_id": ID, **body}]
    for body in ({}, {"name": " 2027 "}, {"name": ""}, {"period_start": "2027-01-15"}, {"period_end": "2027-06-30"}, {"period_end": "x"}, {"name": None}, {"unknown": 1})
  ),
  ["fiscal-periods.update", {"fiscal_period_id": "x", "name": "2027"}],
  *([f"fiscal-periods.{verb}", {"fiscal_period_id": period}] for verb in ON_ONE_YEAR for period in (ID, "x")),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api08_part1_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api08_part1_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("stagedUnlock", "staged_unlock", [[{"fiscal_period_id": ID}, YEAR]])
record("parse", "inputs", PARSED)
