"""Record the employee payroll setup operations and the operation registry from Accounted (agent.api.09 part 2, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api09_part2.py     # writes tests/parity/agent/api09_part2_*.expected.json.gz"""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "7c2b0000-0000-4000-8000-000000000002"
DAYS_LIST, DAYS_SET, DAYS_DELETE = (f"employees.worked-days.{verb}" for verb in ("list", "upsert", "delete"))
BENEFITS = [f"employees.benefits.{verb}" for verb in ("list", "create", "update", "delete")]
LINES = [f"employees.recurring-lines.{verb}" for verb in ("list", "create", "update", "delete")]
_, BENEFIT_ADD, BENEFIT_CHANGE, BENEFIT_REMOVE = BENEFITS
_, LINE_ADD, LINE_CHANGE, LINE_REMOVE = LINES
DELETE = "employees.delete"
IDS = [DAYS_LIST, DAYS_SET, DAYS_DELETE, *BENEFITS, *LINES, DELETE]

EMPLOYEE = {"employee_id": ID}
DAY: dict[str, Any] = {"work_date": "2026-03-02", "hours": 8}
NIGHT: dict[str, Any] = {"work_date": "2026-03-04", "hours": 7.5, "start_time": "22:00", "end_time": "06:00:00", "notes": "Natt"}
BENEFIT: dict[str, Any] = {**EMPLOYEE, "benefit_type": "car", "description": "Bilförmån", "monthly_value": 4275, "valid_from": "2026-01-01"}
BIKE: dict[str, Any] = {**EMPLOYEE, "benefit_type": "bike", "description": "Cykel", "valid_from": "2026-01-01"}
LINE: dict[str, Any] = {**EMPLOYEE, "item_type": "gross_deduction_other", "description": "Cykelavdrag", "amount": -670.17, "valid_from": "2026-01-01"}
THE_BENEFIT = {**EMPLOYEE, "employee_benefit_id": OTHER}
THE_LINE = {**EMPLOYEE, "employee_recurring_line_id": OTHER}

TITLES: list[list[Any]] = [
  *([DAYS_SET, {**EMPLOYEE, "days": days}] for days in ([DAY], [NIGHT, DAY], [DAY, DAY])),
  *([DAYS_DELETE, {**EMPLOYEE, "from": "2026-03-02", "to": to}] for to in ("2026-03-02", "2026-03-31")),
  [BENEFIT_ADD, BENEFIT],
  [BENEFIT_CHANGE, {**THE_BENEFIT, "valid_to": None}],
  [BENEFIT_REMOVE, THE_BENEFIT],
  [LINE_ADD, LINE],
  [LINE_CHANGE, {**THE_LINE, "amount": -1}],
  [LINE_REMOVE, THE_LINE],
  [DELETE, EMPLOYEE],
]

DATES: list[Any] = ["2026-01-01", "2026-1-1", "", None, 20260101]
PARSED: list[list[Any]] = [
  *([op, body] for op in IDS for body in ({}, EMPLOYEE, {**EMPLOYEE, "unknown": 1}, {"employee_id": "x"}, {"employee_id": None})),
  *(
    [op, {**EMPLOYEE, "from": from_, "to": to}]
    for op in (DAYS_LIST, DAYS_DELETE)
    for from_, to in (
      ("2026-01-01", "2026-04-02"),
      ("2026-01-01", "2026-04-03"),
      ("2026-03-02", "2026-03-02"),
      ("2026-03-31", "2026-03-01"),
      ("2026-3-1", "2026-03-31"),
      ("2026-02-30", "2026-03-31"),
      ("2026-01-01", None),
      (1, "2026-03-31"),
    )
  ),
  [DAYS_LIST, {"employee_id": "x", "from": "2026-01-01", "to": "2026-12-31"}],
  *(
    [DAYS_SET, {**EMPLOYEE, "days": days}]
    for days in (
      [],
      None,
      "x",
      [DAY],
      [DAY, NIGHT, DAY],
      [DAY] * 92,
      [DAY] * 93,
      [{**DAY, "hours": 0}],
      [{**DAY, "hours": 24}],
      [{**DAY, "hours": 24.5}],
      [{**DAY, "hours": "8"}],
      [{"work_date": "2026-03-02"}],
      [{"hours": 8}],
      [{**DAY, "start_time": "22:00"}],
      [{**DAY, "end_time": "22:00"}],
      [{**DAY, "start_time": "10pm", "end_time": "06:00"}],
      [{**DAY, "start_time": None, "end_time": None}],
      [{**DAY, "notes": "x" * 2001}],
      [{**DAY, "notes": None}],
      [{**DAY, "salary_run_employee_id": OTHER}],
    )
  ),
  *([DAYS_SET, {**EMPLOYEE, "days": [DAY], "carried_to_run_id": run}] for run in (OTHER, "x", None)),
  *([op, {**EMPLOYEE, "active": active}] for op in (BENEFITS[0], LINES[0]) for active in (True, False, None, "true")),
  [BENEFIT_ADD, BENEFIT],
  *([BENEFIT_ADD, {**BENEFIT, "benefit_type": kind}] for kind in ("bike", "meals", "housing", "wellness", "other", "boat", None)),
  *([BENEFIT_ADD, {**BIKE, **values}] for values in ({}, {"annual_market_value": 15000}, {"monthly_value": 0}, {"annual_market_value": -1})),
  *([BENEFIT_ADD, {**BENEFIT, "monthly_value": value}] for value in (0, 0.005, -1, None, "1")),
  *([BENEFIT_ADD, {**BENEFIT, "description": text}] for text in ("", " ", "x" * 200, "x" * 201, None)),
  *([BENEFIT_ADD, {**BENEFIT, "valid_from": day}] for day in DATES),
  *([BENEFIT_ADD, {**BENEFIT, "valid_to": day}] for day in (*DATES, "2025-12-31")),
  *([BENEFIT_ADD, {**BENEFIT, "metadata": metadata}] for metadata in ({}, {"car": "XC40", "n": 1.5}, None, [])),
  *([BENEFIT_ADD, {**BENEFIT, "is_active": active}] for active in (True, False, None)),
  [BENEFIT_ADD, {"employee_id": "x", "benefit_type": "car", "description": "Bil", "valid_from": "2026-01-01", "valid_to": "2025-01-01"}],
  *(
    [BENEFIT_CHANGE, {**THE_BENEFIT, **change}]
    for change in (
      {},
      {"benefit_type": "bike"},
      {"description": "Ny"},
      {"description": ""},
      {"monthly_value": 4500.5},
      {"monthly_value": -1},
      {"annual_market_value": 12000},
      {"valid_from": None},
      {"valid_to": None},
      {"valid_to": "2026-06-30"},
      {"valid_from": "2026-06-01", "valid_to": "2026-05-31"},
      {"metadata": {}},
      {"is_active": False},
      {"is_active": None},
    )
  ),
  [BENEFIT_CHANGE, {**EMPLOYEE, "valid_to": None}],
  *([BENEFIT_REMOVE, {**EMPLOYEE, "employee_benefit_id": benefit}] for benefit in (OTHER, "x", None)),
  [LINE_ADD, LINE],
  *([LINE_ADD, {**LINE, "amount": amount}] for amount in (0, -0.004, 1, None, "-1")),
  *(
    [LINE_ADD, {**LINE, "item_type": kind}]
    for kind in ("net_deduction_union", "net_deduction_benefit_payment", "gross_deduction_pension", "text", "addition_cash", "addition", None)
  ),
  *([LINE_ADD, {**EMPLOYEE, "item_type": "text", "description": "Lönen består av", "valid_from": "2026-01-01", **more}] for more in ({}, {"amount": 0}, {"amount": -1})),
  *([LINE_ADD, {**LINE, "item_type": "net_deduction_benefit_payment", "benefit_type": kind}] for kind in ("car", "boat", None)),
  [LINE_ADD, {**LINE, "benefit_type": "car"}],
  *([LINE_ADD, {**LINE, "account_number": account}] for account in ("2790", "279", 2790, None)),
  *([LINE_ADD, {**LINE, "valid_to": day}] for day in ("2026-01-01", "2025-12-31", None)),
  *(
    [LINE_CHANGE, {**THE_LINE, **change}]
    for change in (
      {},
      {"item_type": "net_deduction_union"},
      {"amount": -700},
      {"amount": None},
      {"description": "Ny"},
      {"account_number": None},
      {"account_number": "27"},
      {"benefit_type": None},
      {"benefit_type": "car"},
      {"valid_to": None},
      {"valid_from": "2026-06-01", "valid_to": "2026-05-31"},
      {"metadata": {"a": 1}},
      {"is_active": False},
    )
  ),
  [LINE_CHANGE, {**EMPLOYEE, "amount": -1}],
  *([LINE_REMOVE, {**EMPLOYEE, "employee_recurring_line_id": line}] for line in (OTHER, "x", None)),
]

# The switches that hold an operation back, set for one recording of the registry.
SWITCHES: dict[str, dict[str, str]] = {
  "none": {},
  "collections": {"COLLECTIONS_ENABLED": "true"},
  "customer_loss": {"CUSTOMER_LOSS_ENABLED": "true"},
  "counterparty_setoff": {"COUNTERPARTY_SETOFF_ENABLED": "true"},
  "registers": {"BOLAGET_REGISTERS_COMPANY_IDS": ID},
  "bolaget": {"BOLAGET_COMPANY_IDS": ID},
}


def record(export: str, name: str, cases: list[list[Any]], switches: dict[str, str] | None = None) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api09_part2_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api09_part2_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True, env={**os.environ, **(switches or {})})


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("parse", "inputs", PARSED)
for switch, settings in SWITCHES.items():
  record("registry", f"registry_{switch}", [[]], settings)
print(len(PARSED), "inputs")
