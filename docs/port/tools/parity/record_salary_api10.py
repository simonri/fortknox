"""Record the salary.api.10 parity fixtures from Accounted (PLAN §6.2): the v1 worked-days request
contract.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api10.py          # writes the *.expected.json.gz files

| Fixture (under salary/)                  | TS                                                        | Python                                          |
| ---------------------------------------- | --------------------------------------------------------- | ----------------------------------------------- |
| api_worked_days_schemas.expected.json.gz | parity:salary_api10_oracle.ts#apiWorkedDaysIssues         | api.salary.worked_days.ApiWorkedDays*Schema     |

The schema bodies cover each field's checks, the from/to and start/end refinements and the 1..92 days bounds.
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
SALARY = HERE.parents[3] / "services/api/src/api/tests/parity/salary"


def _day(**over: object) -> dict[str, object]:
  return {"work_date": "2026-03-02", "hours": 8, **over}


def schema_cases() -> list[list[object]]:
  bodies: list[tuple[str, object]] = [
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01", "to": "2026-03-31"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01", "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-31", "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-3-1", "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01\n", "to": "x"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {}),
    ("ApiWorkedDaysRangeSchema", {"from": 20260301, "to": "2026-03-01"}),
    ("ApiWorkedDaysRangeSchema", {"from": "2026-03-01", "to": "2026-03-31", "extra": 1}),
    ("ApiWorkedDaySchema", _day()),
    ("ApiWorkedDaySchema", _day(hours=24)),
    ("ApiWorkedDaySchema", _day(hours=24.01)),
    ("ApiWorkedDaySchema", _day(hours=0)),
    ("ApiWorkedDaySchema", _day(hours=-1)),
    ("ApiWorkedDaySchema", _day(hours=0.25)),
    ("ApiWorkedDaySchema", _day(hours="8")),
    ("ApiWorkedDaySchema", {"work_date": "2026-03-02"}),
    ("ApiWorkedDaySchema", _day(start_time="22:00", end_time="06:00")),
    ("ApiWorkedDaySchema", _day(start_time="22:00:00", end_time="06:00:30")),
    ("ApiWorkedDaySchema", _day(start_time="22:00")),
    ("ApiWorkedDaySchema", _day(end_time="06:00")),
    ("ApiWorkedDaySchema", _day(start_time="22:00", end_time=None)),
    ("ApiWorkedDaySchema", _day(start_time="2200", end_time="06:00")),
    ("ApiWorkedDaySchema", _day(start_time="22:00\n", end_time="06:00")),
    ("ApiWorkedDaySchema", _day(notes="Halvdag")),
    ("ApiWorkedDaySchema", _day(notes="x" * 2000)),
    ("ApiWorkedDaySchema", _day(notes="x" * 2001)),
    ("ApiWorkedDaySchema", _day(notes="😀" * 1001)),
    ("ApiWorkedDaySchema", _day(notes=None)),
    ("ApiWorkedDaySchema", _day(salary_run_employee_id="550e8400-e29b-41d4-a716-446655440000")),
    ("ApiWorkedDaySchema", _day(work_date="02-03-2026", hours=30, start_time="x")),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day()]}),
    ("ApiWorkedDaysUpsertSchema", {"days": []}),
    ("ApiWorkedDaysUpsertSchema", {}),
    ("ApiWorkedDaysUpsertSchema", {"days": "x"}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day(), _day(work_date="2026-03-03", hours=0, start_time="08:00")]}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day(work_date=f"2026-01-{i + 1:02d}" if i < 31 else "2026-02-01") for i in range(92)]}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day() for _ in range(93)]}),
    ("ApiWorkedDaysUpsertSchema", {"days": [_day(hours=-1) for _ in range(93)]}),
  ]
  return [[name, json.dumps(body, ensure_ascii=False)] for name, body in bodies]


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("parity:salary_api10_oracle.ts", "apiWorkedDaysIssues", schema_cases(), SALARY / "api_worked_days_schemas.expected.json.gz", t)


if __name__ == "__main__":
  main()
