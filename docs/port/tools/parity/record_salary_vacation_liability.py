"""Record the salary.api.13 (part 1) fixtures from Accounted (PLAN §6.2): the pay of vacation days taken, and the days,
the procentregeln values and the verifikat of the semesterlöneskuld.

  docs/port/tools/parity/setup.sh                                         # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_vacation_liability.py   # writes the *.expected.json.gz files

Fixtures (under salary/), TS export -> Python:
- vacation_days_pay.expected.json.gz: vacation-days-pay.ts#deriveVacationDaysPay -> derive_vacation_days_pay
- procentregeln_day_value.expected.json.gz: vacation-days-pay.ts#procentregelnDayValue -> procentregeln_day_value
- vacation_liability_days.expected.json.gz: vacation-liability-days.ts#vacationLiabilityDays -> vacation_liability_days
- procentregeln_liability_value.expected.json.gz: procentregeln-liability.ts#procentregelnLiabilityValue -> procentregeln_liability_value
- procentregeln_liability_sek.expected.json.gz: procentregeln-liability.ts#procentregelnLiabilitySek -> procentregeln_liability_sek
- remeasure_plan.expected.json.gz: vacation-liability-plan.ts#buildRemeasurePlan -> build_remeasure_plan

Every vacation rule and salary type, short weeks, half days and rates with more than two decimals; payslip histories
with gaps, other rules, corrections and unbooked runs on both vacation years, hires and leavers inside them; staffs on
both cost accounts and several dimension bags, with and without a booked share, around the 1 krona tolerance.
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/salary"
BASES = ["statutory_apr_mar", "calendar"]


def _amount(rng: random.Random, high: float) -> float:
  return round(rng.uniform(0, high), 2)


def _payslips(rng: random.Random, first: tuple[int, int], count: int) -> list[dict[str, object]]:
  """One payslip a month, some missing, not booked, under another rule or doubled by a correction."""
  gaps = rng.random() < 0.4
  out: list[dict[str, object]] = []
  year, month = first
  for _ in range(count):
    day = f"{year}-{month:02d}-25"
    status = rng.choice(["booked", "booked", "booked", "paid", "approved", "review", "corrected"]) if gaps else "booked"
    basis = None if gaps and rng.random() < 0.05 else rng.choice([20000, 40000, _amount(rng, 60000)])
    if not (gaps and rng.random() < 0.08):
      out.append({"salaryRunId": f"run-{day}", "paymentDate": day, "status": status, "vacationBasis": basis})
    if gaps and rng.random() < 0.1:
      out.append({"salaryRunId": f"run-{day}-c", "paymentDate": f"{year}-{month:02d}-28", "status": "booked", "vacationBasis": _amount(rng, 60000)})
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
  return out


def _employment(rng: random.Random) -> tuple[str, str | None]:
  start = rng.choice(["2019-03-01", "2019-03-01", "2025-01-01", "2025-04-01", (date(2025, 1, 1) + timedelta(rng.randint(0, 700))).isoformat()])
  end = (date.fromisoformat(max(start, "2026-01-01")) + timedelta(rng.randint(0, 500))).isoformat() if rng.random() < 0.2 else None
  return start, end


def procentregeln_day_value() -> list[list[object]]:
  rng = random.Random(1301)
  out: list[list[object]] = []
  for _ in range(700):
    start, end = _employment(rng)
    out.append(
      [
        {
          "paymentDate": (date(2026, 1, 1) + timedelta(rng.randint(0, 700))).isoformat(),
          "basis": rng.choice(BASES),
          "employmentStart": start,
          "employmentEnd": end,
          "vacationDaysPerYear": rng.choice([25, 25, 25, 28, 30]),
          "vacationPayRate": rng.choice([None, None, 0.13, 0.144, 0.1337]),
          "payslips": _payslips(rng, (2025, 1), 36),
        }
      ]
    )
  return out


def vacation_days_pay() -> list[list[object]]:
  rng = random.Random(1302)
  out: list[list[object]] = []
  for _ in range(1500):
    counts = [0, 0, 1, 2, 5, 0.5, 1.25, 3.3333]
    earned = rng.choice([25, 13, 30, 1])
    base = rng.choice([480000, 240000, _amount(rng, 900000)])
    case: dict[str, object] = {
      "vacationRule": rng.choice(["sammaloneregeln", "sammaloneregeln", "procentregeln", "procentregeln", "semesterersattning", "none"]),
      "salaryType": rng.choice(["monthly", "monthly", "monthly", "hourly"]),
      "monthlySalary": rng.choice([0, 18000, 40000, 40000, _amount(rng, 90000), 35000.005]),
      "semestertillaggRate": rng.choice([0.0043, 0.0043, 0.008, 0, 0.00435, 0.01]),
      "dailyDivisor": rng.choice([21, 21, 17.33, 13, 0]),
      "paidDaysPerDayOff": rng.choice([1, 1, 1.25, 1.6667, 25 / 18, 0]),
      "days": {key: rng.choice(counts) for key in ("paid", "extraPaid", "saved", "unpaid", "advance")},
    }
    if case["vacationRule"] == "procentregeln":
      case["procentregelnDayValue"] = (
        {"known": False, "reason": {"sv": "saknas", "en": "missing"}}
        if rng.random() < 0.05
        else {
          "known": True,
          "yearStart": "2025-04-01",
          "yearLabel": "2025/2026",
          "base": base,
          "rate": rng.choice([0.12, 0.144, 0.13]),
          "earnedDays": earned,
          "payslips": 12,
          "perDay": round(0.12 * base / earned, 2),
        }
      )
    out.append([case])
  return out


def vacation_liability_days() -> list[list[object]]:
  rng = random.Random(1303)
  out: list[list[object]] = []
  for _ in range(1200):
    basis = rng.choice(BASES)
    year_start = "2026-04-01" if basis == "statutory_apr_mar" else "2026-01-01"
    first = date.fromisoformat(year_start)
    start, end = _employment(rng)
    case: dict[str, object] = {
      "basis": basis,
      "yearStart": year_start,
      "asOfDate": (first + timedelta(rng.choice([364, 363, 0, rng.randint(0, 364)]))).isoformat(),
      "entitledDays": rng.choice([0, 13, 25, 30]),
      "takenDays": rng.choice([0, 5, 12.5, 17.3611, 30]),
      "savedDays": rng.choice([0, 3, 7.25, -1]),
      "vacationDaysPerYear": rng.choice([25, 28, 30]),
      "employmentStart": start,
      "employmentEnd": end,
    }
    if rng.random() < 0.5:
      case["unclosedYearDays"] = rng.choice([0, 1, 4.1667, -2])
    out.append([case])
  return out


def procentregeln_liability_value() -> list[list[object]]:
  rng = random.Random(1304)
  out: list[list[object]] = []
  for _ in range(700):
    start, end = _employment(rng)
    as_of = (date(2026, 1, 1) + timedelta(rng.randint(0, 460))).isoformat()
    slips = _payslips(rng, (2025, 1), 27)
    case: dict[str, object] = {
      "employee": {
        "id": "emp-1",
        "vacation_days_per_year": rng.choice([25, 28, 30]),
        "vacation_pay_rate": rng.choice([None, None, 0.13]),
        "employment_start": start,
        "employment_end": end,
      },
      "basis": rng.choice(BASES),
      "asOfDate": as_of,
      "payslips": slips,
    }
    if rng.random() < 0.4:
      case["inFlightRunId"] = rng.choice(slips)["salaryRunId"]
    out.append([case])
  return out


def procentregeln_liability_sek() -> list[list[object]]:
  rng = random.Random(1305)
  out: list[list[object]] = []
  for _ in range(1200):
    current, saved, unclosed = rng.choice([0, 10, 8.5514]), rng.choice([0, 0, 3.25]), rng.choice([0, 0, 2])
    earning = rng.choice([0, 0, 14.6575])
    days: dict[str, object] = {
      "current_year_days": current,
      "saved_days": saved,
      "earning_days": earning,
      "unclosed_year_days": unclosed,
      "total_days": round(current + saved + unclosed + earning, 4),
    }
    if rng.random() < 0.8:
      days["current_year_earned_days"] = round(current + rng.choice([0, 0, 5]), 4)
    value = {
      "basis": rng.choice(BASES),
      "perDay": rng.choice([None, None, 2304, _amount(rng, 4000)]),
      "earningSek": rng.choice([None, 0, 29400, _amount(rng, 60000)]),
    }
    out.append([days, value, rng.choice([2016, 2419.2, _amount(rng, 4000)])])
  return out


def remeasure_plan() -> list[list[object]]:
  rng = random.Random(1306)
  bags = [None, None, {}, {"1": "100"}, {"1": "200"}, {"1": "300"}]
  out: list[list[object]] = []
  for _ in range(800):
    rows: list[dict[str, object]] = []
    spec: list[dict[str, object]] = []
    near = rng.random() < 0.3
    for n in range(rng.randint(0, 6)):
      account = rng.choice(["7090", "7290", "7290"])
      liability, rate = rng.choice([0, 10000, _amount(rng, 90000)]), rng.choice([0.3142, 0.1021, 0])
      avgifter = round(liability * rate, 2)
      in_valuation = rng.random() < 0.9
      if in_valuation:
        days = {"current_year_days": 5, "current_year_earned_days": 5, "saved_days": 0, "earning_days": 0, "unclosed_year_days": 0, "total_days": 5}
        rows.append(
          {
            "employee_id": f"e{n}",
            "employee_name": f"Employee {n}",
            "vacation_rule": "sammaloneregeln",
            "liability_change_account": account,
            "default_dimensions": rng.choice(bags),
            "days": days,
            "day_value_sek": round(liability / 5, 2),
            "valued_days": 5,
            "earning_sek": 0,
            "day_value_basis": "current_pay",
            "variable_vacation_pay_sek": rng.choice([0, 150.5]),
            "computed_liability_sek": liability,
            "avgifter_rate": rate,
            "computed_avgifter_sek": avgifter,
          }
        )
      if not in_valuation or rng.random() < 0.7:
        spec.append(
          {
            "employeeId": f"e{n}",
            "employeeName": f"Employee {n}",
            "accruedAmount": round(liability + rng.uniform(-1, 1), 2) if near else _amount(rng, 90000),
            "accruedAvgifter": round(avgifter + rng.uniform(-0.6, 0.6), 2) if near else _amount(rng, 30000),
            "liabilityChangeAccount": account,
          }
        )
    booked_2920 = round(sum(float(str(s["accruedAmount"])) for s in spec) + rng.choice([0, 0, 0.01, -400, _amount(rng, 9000)]), 2)
    booked_2940 = round(sum(float(str(s["accruedAvgifter"])) for s in spec) + rng.choice([0, 0, -0.01, 125.67]), 2)
    valuation = {
      "as_of_date": "2026-10-25",
      "basis": "calendar",
      "vacation_year_start": "2026-01-01",
      "day_value_policy": "daily_divisor",
      "settlement_year": 2026,
      "rows": rows,
      "totals": {"computed_liability": 0, "computed_avgifter": 0},
    }
    out.append([valuation, spec, {"booked2920": booked_2920, "booked2940": booked_2940}])
  return out


DAYS_PAY = "src/lib/salary/vacation-days-pay.ts"
PROCENTREGELN = "src/lib/salary/procentregeln-liability.ts"
FIXTURES: list[tuple[str, str, Callable[[], list[list[object]]]]] = [
  (DAYS_PAY, "deriveVacationDaysPay", vacation_days_pay),
  (DAYS_PAY, "procentregelnDayValue", procentregeln_day_value),
  ("src/lib/salary/vacation-liability-days.ts", "vacationLiabilityDays", vacation_liability_days),
  (PROCENTREGELN, "procentregelnLiabilityValue", procentregeln_liability_value),
  (PROCENTREGELN, "procentregelnLiabilitySek", procentregeln_liability_sek),
  ("src/lib/salary/vacation-liability-plan.ts", "buildRemeasurePlan", remeasure_plan),
]


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    for module, export, cases in FIXTURES:
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{cases.__name__}.expected.json.gz")]
      subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
