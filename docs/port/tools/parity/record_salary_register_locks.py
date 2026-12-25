"""Record the salary.delta.15 register refusal fixture from Accounted (PLAN §6.2): the Swedish sentence of every
register refusal.

  docs/port/tools/parity/setup.sh                                      # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_register_locks.py    # writes the *.expected.json.gz file

Fixture (under salary/), TS export -> Python:
- register_refusal_message.expected.json.gz: register-locks.ts#registerRefusalMessageSv -> register_refusal_message_sv

Every code and reason (an unknown one included) through both doors, with the named, later and period runs present, null
and missing, every run status, and no, one, adjacent and spread dates.
"""

import json
import os
import subprocess
import tempfile
from itertools import product
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/salary/register_refusal_message.expected.json.gz"

DOORS = ["dashboard", "api"]
STATUSES = ["draft", "review", "approved", "paid", "booked", "corrected", "unheard_of", None]
DATES = [[], ["2026-10-19"], ["2026-10-19", "2026-10-20"], ["2026-10-19", "2026-10-21", "2026-11-02"]]
LOCK_REASONS = ["run_not_settled", "read_by_settled_run", "late_day_needs_later_run"]
LATE_REASONS = [
  "not_found",
  "not_draft",
  "not_later",
  "not_next",
  "correction_period_filed",
  "correction_without_hand_deduction",
  "employee_not_on_run",
  "calendar_long_leave",
  "hourly_pay",
  "pay_type_changed",
  "not_paid_then",
  "unheard_of",
]


def _run(run_id: str, month: int, status: str | None) -> dict[str, object]:
  return {"salary_run_id": run_id, "status": status, "period_year": 2026, "period_month": month}


def cases() -> list[list[object]]:
  locked, refused = "SALARY_REGISTER_DATES_LOCKED_BY_RUN", "SALARY_REGISTER_LATE_DAY_REFUSED"
  later_runs: list[dict[str, object]] = [{}, {"later_salary_run": None}, {"later_salary_run": _run("run-later", 12, "draft")}]
  out: list[list[object]] = []
  for reason, status, dates, later, door in product(LOCK_REASONS, STATUSES, DATES, later_runs, DOORS):
    out.append([locked, {**_run("run-lock", 9, status), "locked_dates": dates, "reason": reason, **later}, door])
  named: list[dict[str, object]] = [{}, {"salary_run": _run("run-named", 11, "draft")}, {"salary_run": _run("run-named", 11, "review")}]
  periods: list[dict[str, object]] = [{}, {"period_salary_run": _run("run-period", 10, "booked")}]
  for reason, dates, run, later, period, door in product(LATE_REASONS, DATES, named, later_runs, periods, DOORS):
    out.append([refused, {"carried_to_run_id": "run-named", "reason": reason, "late_dates": dates, **run, **later, **period}, door])
  for code, details, door in product([locked, refused, "VALIDATION_ERROR"], [{}, {"field": "x"}, {"salary_run_id": "run-lock"}], DOORS):
    if code != locked or "salary_run_id" not in details:
      out.append([code, details, door])
  return out


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
    command = ["node", str(HERE / "run.mjs"), "src/lib/salary/register-locks.ts", "registerRefusalMessageSv", str(inputs), "--out", str(OUT)]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
