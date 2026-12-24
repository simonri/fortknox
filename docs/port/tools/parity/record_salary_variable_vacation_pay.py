"""Record the salary.api.13 (part 2) fixtures from Accounted (PLAN §6.2): the days off a short week gives and the
semesterlön för rörliga lönedelar under sammalöneregeln.

  docs/port/tools/parity/setup.sh                                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_variable_vacation_pay.py     # writes the *.expected.json.gz files

Fixtures (under salary/), TS export -> Python:
- vacation_days_off_per_year.expected.json.gz: vacation-net-days.ts#daysOffPerYear -> days_off_per_year
- vacation_paid_days_per_day_off.expected.json.gz: vacation-net-days.ts#paidDaysPerDayOff -> paid_days_per_day_off
- vacation_paid_days_as_days_off.expected.json.gz: vacation-net-days.ts#paidDaysAsDaysOff -> paid_days_as_days_off
- summarize_payslip.expected.json.gz: variable-vacation-pay.ts#summarizePayslip -> summarize_payslip
- paid_with_salary_issue.expected.json.gz: variable-vacation-pay.ts#paidWithSalaryIssue -> paid_with_salary_issue
- payslip_variable_vacation_pay.expected.json.gz: variable-vacation-pay.ts#payslipVariableVacationPay -> payslip_variable_vacation_pay
- unpaid_variable_vacation_pay.expected.json.gz: variable-vacation-pay.ts#unpaidVariableVacationPayAtYearEnd -> unpaid_variable_vacation_pay_at_year_end

Every tenth of a working day a week; payslips of every line type and mark under each rule; payslip histories over three
years in every run status with payouts, payments with the salary, corrections below zero and amounts whose semesterlön
falls on half an öre, on both vacation years.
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
RATES = [0.12, 0.12, 0.144, 0.13, 0.1337]
STATUSES = ["booked", "booked", "booked", "paid", "approved", "review", "draft", "corrected"]
LABELS = [
  "Semesteravsättning (sammalöneregeln, tillägg 0,43 %)",
  "Semesteravsättning (sammalöneregeln, tillägg 0,8 %)",
  "Semesteravsättning (procentregeln 12 %)",
  "Semesteravsättning (semesterersättning betald direkt)",
  "Grundlön",
]
ITEM_TYPES = [
  "monthly_salary",
  "hourly_salary",
  "overtime",
  "ob_weekend",
  "ob_night",
  "bonus",
  "commission",
  *["semesterersattning"] * 5,
  "sick_day2_14",
  "gross_deduction_other",
  "net_deduction_union",
  "vacation",
  "text",
]


def _amount(rng: random.Random, high: float) -> float:
  return round(rng.uniform(0, high), 2)


def _pay(rng: random.Random) -> float:
  # 12 % of a multiple of 0,125 kr can end on exactly half an öre.
  return rng.choice([0, 5000, 2500.5, -1200, _amount(rng, 9000), rng.randint(1, 40000) / 8])


def vacation_days_off_per_year() -> list[list[object]]:
  weeks: list[object] = [None, *(n / 10 for n in range(71)), 3.67, 2.33, 4.999]
  return [[paid, week] for paid in (0, 12.5, 25, 28, 30) for week in weeks]


def vacation_paid_days_as_days_off() -> list[list[object]]:
  rng = random.Random(1310)
  return [[rng.choice([0, 5, 25, _amount(rng, 40)]), rng.choice([None, 0, -1, 1, 1.25, 25 / 18, 25 / 13, 2.5])] for _ in range(300)]


def summarize_payslip() -> list[list[object]]:
  rng = random.Random(1311)
  out: list[list[object]] = []
  for _ in range(600):
    lines = [
      {
        "item_type": rng.choice(ITEM_TYPES),
        "amount": rng.choice([None, _amount(rng, 9000), -_amount(rng, 900)]),
        "is_taxable": rng.random() < 0.85,
        "is_vacation_basis": rng.random() < 0.7,
        "is_gross_deduction": rng.random() < 0.1,
        "is_net_deduction": rng.random() < 0.1,
        "calculation_source": rng.choice([None, None, "vacation_compensation", "vacation_pay"]),
        "settles_variable_vacation_pay": rng.random() < 0.4,
      }
      for _ in range(rng.randint(0, 7))
    ]
    steps = [{"label": label} for label in (LABELS[:1] if rng.random() < 0.6 else rng.sample(LABELS, 2))]
    for li in lines:
      if li["item_type"] == "semesterersattning" and rng.random() < 0.7:
        li["calculation_source"], li["settles_variable_vacation_pay"] = rng.choice([("vacation_compensation", False), (None, True)])
    row: dict[str, object] = {
      "salaryRunId": "r",
      "paymentDate": "2026-01-25",
      "status": rng.choice(STATUSES),
      "calculationBreakdown": rng.choice([*[{"steps": steps}] * 9, {"steps": "nope"}, {}, None]),
      "lines": lines,
    }
    if rng.random() < 0.8:
      row["salaryType"] = rng.choice(["monthly", "hourly"])
    out.append([row])
  return out


def paid_with_salary_issue() -> list[list[object]]:
  rng = random.Random(1312)
  out: list[list[object]] = []
  for _ in range(600):
    pay, rate = _pay(rng), rng.choice(RATES)
    own = round(pay * rate, 2)
    lines: list[dict[str, object]] = [
      {
        "itemType": rng.choice(["semesterersattning", "semesterersattning", "semesterersattning", "bonus"]),
        "amount": rng.choice([own, own, own / 2, 0.01, -5, 0, _amount(rng, 1200)]),
        **({"settlesVariableVacationPay": True} if rng.random() < 0.8 else {}),
      }
      for _ in range(rng.randint(0, 3))
    ]
    rule = rng.choice(["sammaloneregeln", "sammaloneregeln", "sammaloneregeln", "procentregeln", "none"])
    out.append([{"vacationRule": rule, "lines": lines, "variablePay": pay, "rate": rate}])
  return out


def _runs(rng: random.Random, rate: float) -> list[dict[str, object]]:
  """Payslips over 2025 to 2027, one most months and sometimes two."""
  out: list[dict[str, object]] = []
  for n in range(rng.randint(0, 24)):
    day = (date(2025, 1, 1) + timedelta(rng.randint(0, 1094))).isoformat()
    pay = _pay(rng)
    run: dict[str, object] = {
      "salaryRunId": f"run-{n}",
      "paymentDate": rng.choice([day, day, day, "2026-01-01", "2025-12-31", "2026-04-01", "2026-03-31"]),
      "status": rng.choice(STATUSES),
      "sammaloneregeln": rng.random() < 0.85,
      "variablePay": pay,
      "payout": rng.choice([0, 0, 0, 0, 300, _amount(rng, 900)]),
    }
    if rng.random() < 0.4:
      run["paidWithSalary"] = rng.choice([round(pay * rate, 2), _amount(rng, 1200), -100])
    out.append(run)
  return out


def payslip_variable_vacation_pay() -> list[list[object]]:
  rng = random.Random(1313)
  out: list[list[object]] = []
  for _ in range(1200):
    rate = rng.choice(RATES)
    given: dict[str, object] = {
      "paymentDate": (date(2026, 1, 1) + timedelta(rng.randint(0, 600))).isoformat(),
      "basis": rng.choice(BASES),
      "rate": rate,
      "runs": _runs(rng, rate),
      "finalSettlement": rng.random() < 0.4,
      "thisRunVariablePay": _pay(rng),
    }
    if rng.random() < 0.5:
      given["thisRunPaidWithSalary"] = rng.choice([120, _amount(rng, 900)])
    out.append([given])
  return out


def unpaid_variable_vacation_pay() -> list[list[object]]:
  rng = random.Random(1314)
  out: list[list[object]] = []
  for _ in range(700):
    rate = rng.choice(RATES)
    start = f"{rng.choice([2026, 2027])}-{rng.choice(['01', '04'])}-01"
    out.append([{"closingYearStart": start, "rate": rate, "runs": _runs(rng, rate)}])
  return out


NET_DAYS = "src/lib/salary/vacation-net-days.ts"
VARIABLE_PAY = "src/lib/salary/variable-vacation-pay.ts"
FIXTURES: list[tuple[str, str, str, Callable[[], list[list[object]]]]] = [
  (NET_DAYS, "daysOffPerYear", "vacation_days_off_per_year", vacation_days_off_per_year),
  (NET_DAYS, "paidDaysPerDayOff", "vacation_paid_days_per_day_off", vacation_days_off_per_year),
  (NET_DAYS, "paidDaysAsDaysOff", "vacation_paid_days_as_days_off", vacation_paid_days_as_days_off),
  (VARIABLE_PAY, "summarizePayslip", "summarize_payslip", summarize_payslip),
  (VARIABLE_PAY, "paidWithSalaryIssue", "paid_with_salary_issue", paid_with_salary_issue),
  (VARIABLE_PAY, "payslipVariableVacationPay", "payslip_variable_vacation_pay", payslip_variable_vacation_pay),
  (VARIABLE_PAY, "unpaidVariableVacationPayAtYearEnd", "unpaid_variable_vacation_pay", unpaid_variable_vacation_pay),
]


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    for module, export, name, cases in FIXTURES:
      inputs = Path(tmp) / f"{name}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
      subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
