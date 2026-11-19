"""Re-record the salary parity fixtures from Accounted (PLAN §6.2): the tax and format outputs salary.api.01 ported
early, so each is pinned to the TS before the calculation and payment chunks build on it.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary.py                # writes the *.expected.json.gz files

| Fixture (under salary/)                       | TS                                                           | Python                                                  |
| --------------------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------- |
| validate_one_off_tax_line.expected.json.gz    | src/lib/salary/one-off-tax.ts#validateOneOffTaxLine          | api.salary.one_off_tax.validate_one_off_tax_line        |
| group_one_off_bases_by_rate.expected.json.gz  | src/lib/salary/one-off-tax.ts#groupOneOffBasesByRate         | api.salary.one_off_tax.group_one_off_bases_by_rate      |
| one_off_tax_for_group.expected.json.gz        | src/lib/salary/one-off-tax.ts#oneOffTaxForGroup              | api.salary.one_off_tax.one_off_tax_for_group            |
| calculate_bike_benefit.expected.json.gz       | src/lib/salary/benefits.ts#calculateBikeBenefit              | api.salary.benefits.calculate_bike_benefit              |
| is_swedish_holiday_iso.expected.json.gz       | src/lib/tax/swedish-holidays.ts#isSwedishHolidayISO          | (the tax stub; the premium test fakes it with this)     |
| compute_premium_lines.expected.json.gz        | src/lib/salary/shift-premium-engine.ts#computePremiumLines   | api.salary.shift_premium_engine.compute_premium_lines   |
| mask_personnummer.expected.json.gz            | src/lib/salary/personnummer-format.ts#maskPersonnummer       | api.salary.personnummer.mask_personnummer               |
| format_personnummer.expected.json.gz          | src/lib/salary/personnummer-format.ts#formatPersonnummer     | api.salary.personnummer.format_personnummer             |
| extract_last4.expected.json.gz                | src/lib/salary/personnummer-format.ts#extractLast4           | api.salary.personnummer.extract_last4                   |
| extract_birth_date.expected.json.gz           | src/lib/salary/personnummer-format.ts#extractBirthDate       | api.salary.personnummer.extract_birth_date              |
| calculate_age.expected.json.gz                | src/lib/salary/personnummer-format.ts#calculateAge           | api.salary.personnummer.calculate_age                   |
| calculate_age_at_year_start.expected.json.gz  | src/lib/salary/personnummer-format.ts#calculateAgeAtYearStart| api.salary.personnummer.calculate_age_at_year_start     |
| expand_personnummer_to_12.expected.json.gz    | src/lib/salary/personnummer-format.ts#expandPersonnummerTo12 | api.salary.personnummer.expand_personnummer_to_12       |
| get_line_item_account.expected.json.gz        | src/lib/salary/account-mapping.ts#getLineItemAccount         | api.salary.account_mapping.get_line_item_account        |

extractBirthDate and calculateAge get digit strings of at least 8 digits, the validated personnummer their callers
pass (an empty slice is NaN in the TS). The holiday fixture covers every day of the premium cases' date range.

The recorder runs with TZ=UTC (expandPersonnummerTo12 reads `now` in local time). The inputs are seeded, so a
re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
SALARY = HERE.parents[3] / "services/api/src/api/tests/parity/salary"
SEED = 20261120
UNDEFINED = {"$undefined": True}

ONE_OFF_TYPES = ["bonus", "commission", "other", "correction", "semesterersattning", "monthly_salary", "hourly_salary", "expense_reimbursement", "ob_night"]
LINE_ITEM_TYPES = [
  "monthly_salary",
  "hourly_salary",
  "overtime",
  "overtime_50",
  "overtime_100",
  "ob_weekday_evening",
  "ob_weekend",
  "ob_night",
  "ob_holiday",
  "bonus",
  "commission",
  "gross_deduction_pension",
  "gross_deduction_other",
  "benefit_car",
  "benefit_housing",
  "benefit_meals",
  "benefit_wellness",
  "benefit_bike",
  "benefit_other",
  "sick_karens",
  "sick_day2_14",
  "sick_day15_plus",
  "vab",
  "parental_leave",
  "unpaid_leave",
  "vacation",
  "semesterersattning",
  "traktamente_taxfree",
  "traktamente_taxable",
  "mileage_taxfree",
  "mileage_taxable",
  "expense_reimbursement",
  "net_deduction_advance",
  "net_deduction_union",
  "net_deduction_benefit_payment",
  "net_deduction_other",
  "oresavrundning",
  "correction",
  "other",
  "unknown_type",
]
PREMIUM_TYPES = ["overtime_50", "overtime_100", "ob_weekday_evening", "ob_weekend", "ob_night", "ob_holiday"]
HOLIDAY_FROM = date(2025, 12, 1)
HOLIDAY_TO = date(2027, 1, 31)


def digits(rng: random.Random, n: int) -> str:
  return "".join(rng.choice("0123456789") for _ in range(n))


def money(rng: random.Random) -> object:
  pick = rng.random()
  if pick < 0.05:
    return 0
  if pick < 0.08:
    return {"$num": "-0"}
  if pick < 0.5:
    return rng.randint(1, 10**7) / 100
  if pick < 0.65:
    return rng.randint(1, 10**7) / 1000
  if pick < 0.8:
    return rng.choice([0.005, 0.015, 1.005, 2.675, 5000.005, 0.1, 0.2, 0.3, 1234.565, 99.995, 0.001, 10.075])
  if pick < 0.9:
    return -rng.randint(1, 10**6) / 100
  return float(rng.randint(1, 200_000))


def percent(rng: random.Random) -> object:
  pick = rng.random()
  if pick < 0.1:
    return None
  if pick < 0.15:
    return UNDEFINED
  if pick < 0.6:
    return rng.choice([0, 10, 25, 30, 34, 50, 55, 100])
  if pick < 0.8:
    return rng.randint(0, 10_000) / 100
  return rng.choice([-1, -0.01, 100.01, 150, 33.333, 12.345, {"$num": "NaN"}, {"$num": "Infinity"}, {"$num": "-0"}])


def one_off_line(rng: random.Random) -> dict[str, object]:
  return {
    "one_off_tax_percent": percent(rng),
    "item_type": rng.choice(ONE_OFF_TYPES),
    "amount": money(rng),
    "is_taxable": rng.random() < 0.85,
    "is_gross_deduction": rng.random() < 0.1,
    "is_net_deduction": rng.random() < 0.1,
  }


def group_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [[[]], [[{"amount": 0.1, "oneOffTaxPercent": 30}, {"amount": 0.2, "oneOffTaxPercent": 30}]]]
  out.append([[{"amount": 1.005, "oneOffTaxPercent": 30} for _ in range(7)]])
  out.append([[{"amount": 100, "oneOffTaxPercent": None}, {"amount": 50, "oneOffTaxPercent": UNDEFINED}, {"amount": 25.5}]])
  while len(out) < n:
    lines = []
    for _ in range(rng.randint(1, 12)):
      line: dict[str, object] = {"amount": money(rng)}
      pick = rng.random()
      if pick < 0.75:
        line["oneOffTaxPercent"] = rng.choice([10, 25, 30, 34, 50, 55, 12.5, 33.33])
      elif pick < 0.9:
        line["oneOffTaxPercent"] = None
      lines.append(line)
    out.append([lines])
  return out


def tax_group_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for basis in (0, 0.01, 1, 3.33, 100, 1234.5, 5000.005, 10000, 49999.99, 123456.78):
    for pct in (0, 10, 30, 33.33, 50, 55, 100):
      for rounding in ("truncate", "nearest"):
        out.append([basis, pct, rounding])
  while len(out) < n:
    basis = money(rng)
    out.append([basis, rng.choice([0, 10, 25, 30, 34, 50, 55, 100, rng.randint(0, 10_000) / 100]), rng.choice(["truncate", "nearest"])])
  return out


def bike_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [[v] for v in (0, 1, 2999.99, 3000, 3000.01, 3001, 3012, 15000, 15000.5, -100, 4500.555, 1e9)]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.5:
      out.append([rng.randint(0, 3_000_000) / 100])
    elif pick < 0.8:
      out.append([rng.randint(0, 50_000)])
    else:
      out.append([rng.randint(0, 3_000_000) / 1000])
  return out


def time_text(rng: random.Random) -> str:
  h, m = rng.randint(0, 23), rng.choice([0, 0, 0, 15, 30, 45, 7])
  return f"{h:02d}:{m:02d}" if rng.random() < 0.5 else f"{h:02d}:{m:02d}:00"


def rule(rng: random.Random, i: int, employee_ids: list[str]) -> dict[str, object]:
  item_type = rng.choice(PREMIUM_TYPES)
  days = sorted(rng.sample(range(1, 8), rng.randint(1, 7)))
  all_employees = rng.random() < 0.7
  return {
    "id": f"rule-{i}",
    "company_id": "co-1",
    "name": rng.choice(["", "", "OB kväll", "Natt-OB", "Helg", "Övertid"]),
    "applies_to_all_employees": all_employees,
    "applies_to_employee_ids": [] if all_employees else rng.sample(employee_ids, rng.randint(0, len(employee_ids))),
    "day_of_week": days,
    "start_time": time_text(rng),
    "end_time": time_text(rng),
    "premium_percent": rng.choice([25, 40, 50, 70, 100, 12.5, 33.3, rng.randint(1, 20_000) / 100]),
    "item_type": item_type,
    "priority": rng.choice([0, 0, 1, 2, 5]),
    "is_active": rng.random() < 0.9,
    "created_at": "2026-01-01T00:00:00.000Z",
    "updated_at": "2026-01-01T00:00:00.000Z",
    "created_by": None,
  }


def worked_day(rng: random.Random) -> dict[str, object]:
  day = HOLIDAY_FROM + timedelta(days=rng.randint(0, (HOLIDAY_TO - HOLIDAY_FROM).days))
  out: dict[str, object] = {"work_date": day.isoformat(), "hours": rng.choice([0, 1, 4, 7.5, 8, 8, 10, 12, -1, 2.25])}
  pick = rng.random()
  if pick < 0.7:
    out["start_time"] = time_text(rng)
    out["end_time"] = time_text(rng)
  elif pick < 0.8:
    out["start_time"] = time_text(rng)
    out["end_time"] = None
  elif pick < 0.9:
    out["start_time"] = None
  return out


def premium_cases(rng: random.Random, n: int) -> list[list[object]]:
  employee_ids = ["emp-1", "emp-2", "emp-3"]
  # The ported route cases: a 22:00-06:00 night shift on a weekday, and midsommarafton.
  night = {
    "id": "rule-night",
    "company_id": "co-1",
    "name": "",
    "applies_to_all_employees": True,
    "applies_to_employee_ids": [],
    "day_of_week": [1, 2, 3, 4, 5, 6, 7],
    "start_time": "22:00",
    "end_time": "06:00",
    "premium_percent": 70,
    "item_type": "ob_night",
    "priority": 0,
    "is_active": True,
    "created_at": "2026-01-01T00:00:00.000Z",
    "updated_at": "2026-01-01T00:00:00.000Z",
    "created_by": None,
  }
  holiday = {**night, "id": "rule-holiday", "item_type": "ob_holiday", "start_time": "00:00", "end_time": "00:00", "premium_percent": 100, "priority": 1}
  out: list[list[object]] = [
    [{"employeeId": "emp-1", "baseHourlyRate": 200, "workedDays": [{"work_date": "2026-07-01", "hours": 8, "start_time": "22:00:00", "end_time": "06:00:00"}], "rules": [night]}],
    [{"employeeId": "emp-1", "baseHourlyRate": 200, "workedDays": [{"work_date": "2026-06-19", "hours": 8, "start_time": "08:00", "end_time": "16:00"}], "rules": [night, holiday]}],
    [{"employeeId": "emp-1", "baseHourlyRate": 0, "workedDays": [{"work_date": "2026-06-19", "hours": 8}], "rules": [night]}],
    [{"employeeId": "emp-1", "baseHourlyRate": 200, "workedDays": [], "rules": [night]}],
    [{"employeeId": "emp-1", "baseHourlyRate": 200, "workedDays": [{"work_date": "2026-06-19", "hours": 8}], "rules": []}],
  ]
  while len(out) < n:
    rules = [rule(rng, i, employee_ids) for i in range(rng.randint(1, 6))]
    days = [worked_day(rng) for _ in range(rng.randint(1, 10))]
    rate = rng.choice([150, 200, 187.5, 212.34, rng.randint(10_000, 80_000) / 100, 333.333])
    out.append([{"employeeId": rng.choice(employee_ids), "baseHourlyRate": rate, "workedDays": days, "rules": rules}])
  return out


def pnr_corpus(rng: random.Random, n: int) -> list[str]:
  out = ["", "199001011234", "19900101-1234", "900101-1234", "9001011234", "199001611234", "abc", "1990-01-01 12 34", "12345678"]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.5:
      out.append(f"{rng.choice(['19', '20'])}{digits(rng, 2)}{rng.randint(1, 12):02d}{rng.randint(1, 31) + rng.choice([0, 0, 60]):02d}{rng.choice(['-', '', '+'])}{digits(rng, 4)}")
    elif pick < 0.7:
      out.append(f"{digits(rng, 2)}{rng.randint(1, 12):02d}{rng.randint(1, 31) + rng.choice([0, 0, 60]):02d}{rng.choice(['-', '', '+', ' '])}{digits(rng, 4)}")
    elif pick < 0.85:
      out.append(digits(rng, rng.randint(0, 14)))
    else:
      out.append("".join(rng.choice("0123456789-+ abX") for _ in range(rng.randint(0, 16))))
  return out


def birth_corpus(rng: random.Random, n: int) -> list[str]:
  out = []
  while len(out) < n:
    out.append(f"{rng.choice(['19', '20'])}{digits(rng, 2)}{rng.randint(1, 12):02d}{rng.randint(1, 31) + rng.choice([0, 0, 60]):02d}{rng.choice(['-', ''])}{digits(rng, 4)}")
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  env = {**os.environ, "TZ": "UTC"}
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env=env)


def main() -> None:
  rng = random.Random(SEED)
  SALARY.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    one_off = "src/lib/salary/one-off-tax.ts"
    record(one_off, "validateOneOffTaxLine", [[one_off_line(rng)] for _ in range(3_000)], SALARY / "validate_one_off_tax_line.expected.json.gz", t)
    record(one_off, "groupOneOffBasesByRate", group_cases(rng, 800), SALARY / "group_one_off_bases_by_rate.expected.json.gz", t)
    record(one_off, "oneOffTaxForGroup", tax_group_cases(rng, 2_000), SALARY / "one_off_tax_for_group.expected.json.gz", t)
    record("src/lib/salary/benefits.ts", "calculateBikeBenefit", bike_cases(rng, 1_500), SALARY / "calculate_bike_benefit.expected.json.gz", t)
    days = [(HOLIDAY_FROM + timedelta(days=i)).isoformat() for i in range((HOLIDAY_TO - HOLIDAY_FROM).days + 1)]
    record("src/lib/tax/swedish-holidays.ts", "isSwedishHolidayISO", [[d] for d in days], SALARY / "is_swedish_holiday_iso.expected.json.gz", t)
    record("src/lib/salary/shift-premium-engine.ts", "computePremiumLines", premium_cases(rng, 1_500), SALARY / "compute_premium_lines.expected.json.gz", t)

    fmt = "src/lib/salary/personnummer-format.ts"
    corpus = pnr_corpus(rng, 2_000)
    record(fmt, "maskPersonnummer", [[v] for v in corpus], SALARY / "mask_personnummer.expected.json.gz", t)
    record(fmt, "formatPersonnummer", [[v] for v in corpus], SALARY / "format_personnummer.expected.json.gz", t)
    record(fmt, "extractLast4", [[v] for v in corpus], SALARY / "extract_last4.expected.json.gz", t)
    births = birth_corpus(rng, 1_500)
    record(fmt, "extractBirthDate", [[v] for v in births], SALARY / "extract_birth_date.expected.json.gz", t)
    at_dates = ["2026-01-01", "2026-12-31", "2026-06-15", "2000-02-29", "2027-03-01"]
    record(
      fmt,
      "calculateAge",
      [[v, rng.choice(at_dates + [f"{rng.randint(1990, 2040)}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"])] for v in births],
      SALARY / "calculate_age.expected.json.gz",
      t,
    )
    record(fmt, "calculateAgeAtYearStart", [[v, rng.randint(1990, 2040)] for v in births], SALARY / "calculate_age_at_year_start.expected.json.gz", t)
    nows = ["2026-11-20T12:00:00.000Z", "2026-01-01T12:00:00.000Z", "2000-06-15T12:00:00.000Z", "2099-12-31T12:00:00.000Z"]
    record(
      fmt,
      "expandPersonnummerTo12",
      [[v, {"$date": rng.choice(nows)}] for v in corpus],
      SALARY / "expand_personnummer_to_12.expected.json.gz",
      t,
    )
    employment = ["employee", "company_owner", "board_member", "contractor", UNDEFINED]
    record(
      "src/lib/salary/account-mapping.ts",
      "getLineItemAccount",
      [[item, emp] for item in LINE_ITEM_TYPES for emp in employment],
      SALARY / "get_line_item_account.expected.json.gz",
      t,
    )


if __name__ == "__main__":
  main()
