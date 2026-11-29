"""Re-record the salary calculation parity fixtures (PLAN §6.2): the tax tables, the engine, the absence derivation
and the leave calculators that salary.api.01 ported early for the calculate route.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_calculation.py      # writes the *.expected.json.gz files

| Fixture (under salary/)                       | TS (parity:salary_calculation_oracle.ts#...)              | Python                                          |
| --------------------------------------------- | --------------------------------------------------------- | ----------------------------------------------- |
| tax_tables_fallback.expected.json.gz          | fallbackTables (FALLBACK_TAX_TABLES)                      | api.salary.tax_tables_fallback                  |
| tax_lookup_grid.expected.json.gz              | lookupFallback (lookupTaxAmount over the fallback rates)  | api.salary.tax_tables.lookup_tax_amount         |
| tax_lookup_rates.expected.json.gz             | lookupRates (hand-built rate sets: gaps, clamps, columns) | api.salary.tax_tables.lookup_tax_amount         |
| tax_percentage.expected.json.gz               | percentageTax (jämkning and the flat 30 %)                | api.salary.tax_tables.calculate_*_tax           |
| calculate_salary.expected.json.gz             | calculateWithFallback (calculateSalary)                   | api.salary.calculation_engine.calculate_salary  |
| monthly_base_salary.expected.json.gz          | baseSalary / prorate                                      | api.salary.calculation_engine                   |
| engine_helpers.expected.json.gz               | engineHelpers, vacationAccrual                            | api.salary.calculation_engine                   |
| derive_absence.expected.json.gz               | derive (deriveAbsenceLineItems)                           | api.salary.derive_absence_line_items            |
| sjukloneperioder.expected.json.gz             | sjukloneperioder                                          | api.salary.derive_absence_line_items            |
| calendar_leave.expected.json.gz               | calendarLeave (calendarLeaveDeduction)                    | api.salary.calendar_leave                       |
| absence_calculator.expected.json.gz           | absenceCalculator, vacationPay                            | api.salary.absence_calculator                   |

The lookup grid runs every table (29-42) and column (1-6) of the 2026 fallback at each bracket's boundaries and
one krona either side, the open-ended top row, incomes far above it, 0, negatives and öre amounts. The engine cases
carry plaintext personnummer (decryptPersonnummer returns a 12-digit value as is) and an undecryptable one for the
standard-rate fallback. Inputs are seeded: a re-record against the same Accounted commit is byte-identical.
"""

import importlib.util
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
ORACLE = "parity:salary_calculation_oracle.ts"
SEED = 20261122
UNDEFINED = {"$undefined": True}

CONFIG = {
  "configYear": 2026,
  "avgifterTotal": 0.3142,
  "avgifterAlderspension": 0.1021,
  "avgifterSjukforsakring": 0.0355,
  "avgifterForaldraforsakring": 0.02,
  "avgifterEfterlevandepension": 0.003,
  "avgifterArbetsmarknad": 0.0264,
  "avgifterArbetsskada": 0.001,
  "avgifterAllmanLoneavgift": 0.1262,
  "avgifterReduced65plus": 0.1021,
  "avgifterYouthRate": 0.2081,
  "avgifterYouthSalaryCap": 25000,
  "avgifterVaxaStodRate": 0.1021,
  "avgifterVaxaStodCap": 35000,
  "avgifterMinimumAnnual": 1000,
  "egenavgifterTotal": 0.2897,
  "slpRate": 0.2426,
  "prisbasbelopp": 59200,
  "inkomstbasbelopp": 83400,
  "maxPgi": 625500,
  "sgiCeiling": 592000,
  "statligSkattBrytpunkt": 660400,
  "traktamenteHeldag": 300,
  "traktamenteHalvdag": 150,
  "traktamenteNatt": 150,
  "milersattningEgenBil": 25,
  "milersattningFormansbilFossil": 12,
  "milersattningFormansbilEl": 9.5,
  "kostformanHeldag": 310,
  "kostformanLunch": 124,
  "kostformanFrukost": 62,
  "friskvardCap": 5000,
  "bilformanSlr": 0.0255,
  "sjuklonRate": 0.8,
  "karensavdragFactor": 0.2,
  "maxKarensavdragPerYear": 10,
  "reducedAvgiftAge": 67,
}

POLICY_OPTIONS = {
  "partial_month": ["workdays", "annual_calendar_days"],
  "sick_rate": ["daily_divisor", "annual_hourly"],
  "long_leave": ["workdays", "calendar_after_five_workdays"],
  "leave_context": ["all_registered", "through_deviation_end"],
  "net_rounding": ["up", "nearest"],
  "one_off_tax_rounding": ["truncate", "nearest"],
}

# (itemType, isTaxable, isAvgiftBasis, isVacationBasis, isGrossDeduction, isNetDeduction, sign)
LINE_KINDS = [
  ("monthly_salary", True, True, True, False, False, 1),
  ("hourly_salary", True, True, True, False, False, 1),
  ("overtime", True, True, True, False, False, 1),
  ("overtime_50", True, True, True, False, False, 1),
  ("ob_weekend", True, True, True, False, False, 1),
  ("bonus", True, True, True, False, False, 1),
  ("commission", True, True, False, False, False, 1),
  ("other", True, True, False, False, False, 0),
  ("correction", True, True, True, False, False, 0),
  ("semesterersattning", True, True, False, False, False, 1),
  ("sick_karens", True, True, False, True, False, -1),
  ("sick_day2_14", True, True, True, True, False, -1),
  ("vab", True, True, True, True, False, -1),
  ("unpaid_leave", True, True, False, False, False, -1),
  ("vacation", True, True, True, False, False, -1),
  ("gross_deduction_pension", False, False, False, True, False, -1),
  ("gross_deduction_other", False, False, False, True, False, -1),
  ("net_deduction_other", False, False, False, False, True, -1),
  ("net_deduction_benefit_payment", False, False, False, False, True, -1),
  ("benefit_car", True, True, False, False, False, 1),
  ("benefit_meals", True, True, False, False, False, 1),
  ("expense_reimbursement", False, False, False, False, False, 1),
  ("mileage_taxfree", False, False, False, False, False, 1),
  ("traktamente_taxfree", False, False, False, False, False, 0),
]


def money(rng: random.Random, lo: float, hi: float) -> float:
  return round(rng.uniform(lo, hi), rng.choice([0, 0, 2, 2, 2, 3]))


def pnr(rng: random.Random) -> str:
  pick = rng.random()
  if pick < 0.06:
    return "a1b2c3d4e5f6"  # does not decrypt: the standard-rate fallback
  year = rng.choice([1935, 1937, 1938, 1950, 1958, 1959, 1960, 1975, 1990, 2002, 2003, 2004, 2005, 2007, 2008, 2009])
  return f"{year}{rng.randint(1, 12):02d}{rng.randint(1, 28):02d}{rng.randint(0, 9999):04d}"


def month_end(y: int, m: int) -> date:
  return (date(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)


def line(rng: random.Random) -> dict[str, object]:
  item, tax, avg, vac, gross, net, sign = rng.choice(LINE_KINDS)
  amount = money(rng, 0.01, 15000)
  if sign < 0 or (sign == 0 and rng.random() < 0.4):
    amount = -amount
  out: dict[str, object] = {
    "itemType": item,
    "amount": amount,
    "isTaxable": tax,
    "isAvgiftBasis": avg,
    "isVacationBasis": vac,
    "isGrossDeduction": gross,
    "isNetDeduction": net,
  }
  r = rng.random()
  if item in ("bonus", "commission", "other", "correction", "semesterersattning") and amount > 0 and r < 0.35:
    out["oneOffTaxPercent"] = rng.choice([30, 34, 32.5, 0, 100, 51.25])
  elif r < 0.005:
    out["oneOffTaxPercent"] = 30  # on a row that may not carry it: the engine's guard throws
  elif r < 0.5:
    out["oneOffTaxPercent"] = None
  return out


def policy(rng: random.Random) -> object:
  if rng.random() < 0.3:
    return UNDEFINED
  return {k: rng.choice(v) for k, v in POLICY_OPTIONS.items()}


def config(rng: random.Random) -> dict[str, object]:
  out = dict(CONFIG)
  if rng.random() < 0.1:
    out["avgifterYouthRate"] = None
  if rng.random() < 0.1:
    out["avgifterYouthSalaryCap"] = rng.choice([None, 0])
  if rng.random() < 0.1:
    out["avgifterVaxaStodCap"] = rng.choice([None, 0, 20000])
  return out


def engine_cases(rng: random.Random, n: int) -> list[list[object]]:
  out = []
  for _ in range(n):
    year = 2026 if rng.random() < 0.92 else 2027
    month = rng.randint(1, 12)
    pay = date(year, month, rng.choice([1, 15, 25, 28]))
    period_start = date(year, month, 1)
    period_end = month_end(year, month)
    salary_type = "monthly" if rng.random() < 0.8 else "hourly"
    table = rng.choice([None, None, 0, *range(29, 43), 99]) if rng.random() < 0.9 else 33
    column = rng.randint(1, 6)
    jamkning = rng.choice([None, None, None, 0.7, 15.5, 25, 30, 0])
    vaxa = rng.random() < 0.25
    emp_start = rng.choice(
      [
        UNDEFINED,
        "2020-01-01",
        "2024-04-15",
        "2024-05-01",
        (period_start + timedelta(days=rng.randint(0, 30))).isoformat(),
        (period_start + timedelta(days=rng.randint(32, 60))).isoformat(),
      ]
    )
    emp_end = rng.choice([UNDEFINED, None, None, (period_start + timedelta(days=rng.randint(-20, 40))).isoformat()])
    inp: dict[str, object] = {
      "employmentType": rng.choice(["employee", "company_owner", "board_member"]),
      "salaryType": salary_type,
      "monthlySalary": rng.choice([0, 25000, 31500, 40000, 42000.5, 85000, 123456.78, money(rng, 5000, 160000)]),
      "employmentDegree": rng.choice([100, 100, 50, 75, 10, 33.3]),
      "taxTableNumber": table,
      "taxColumn": column,
      "isSidoinkomst": rng.random() < 0.1,
      "jamkningPercentage": jamkning,
      "jamkningValidFrom": rng.choice([None, f"{year}-01-01", f"{year}-06-01"]),
      "jamkningValidTo": rng.choice([None, f"{year}-12-31", f"{year}-06-30"]),
      "fSkattStatus": rng.choice(["a_skatt", "a_skatt", "a_skatt", "f_skatt", "not_verified", "fa_skatt"]),
      "personnummer": pnr(rng),
      "paymentDate": pay.isoformat(),
      "vacationRule": rng.choice(["procentregeln", "sammaloneregeln", "none", "semesterersattning"]),
      "vacationDaysPerYear": rng.choice([25, 30, 28, 32]),
      "semestertillaggRate": rng.choice([0.0043, 0.008, 0.0082]),
      "vacationPayRate": rng.choice([UNDEFINED, None, 0.12, 0.135, 0.144]),
      "dailyDivisor": rng.choice([UNDEFINED, 21, 13]),
      "vaxaStodEligible": vaxa,
      "vaxaStodStart": rng.choice(["2025-06-01", f"{year}-01-01", "2024-01-01"]) if vaxa else None,
      "vaxaStodEnd": rng.choice([None, f"{year}-12-31", f"{year}-03-31"]) if vaxa else None,
      "lineItems": [line(rng) for _ in range(rng.choice([0, 0, 1, 2, 3, 5, 8]))],
      "roundNetToWholeKrona": rng.choice([UNDEFINED, False, True, True]),
      "calculationPolicy": policy(rng),
      "periodStart": period_start.isoformat() if rng.random() < 0.85 else UNDEFINED,
      "periodEnd": period_end.isoformat() if rng.random() < 0.85 else UNDEFINED,
      "employmentStart": emp_start,
      "employmentEnd": emp_end,
    }
    if salary_type == "hourly":
      inp["hourlyRate"] = rng.choice([UNDEFINED, 0, 185.5, 250, money(rng, 120, 600)])
      inp["hoursWorked"] = rng.choice([UNDEFINED, 0, 160, 37.5, money(rng, 1, 200)])
    pairs = [[table, column]] if table else []
    if rng.random() < 0.05:
      pairs = []
    out.append([inp, config(rng), pairs])
  return out


def grid_cases() -> list[list[object]]:
  """Every bracket boundary of the 2026 fallback (and one krona either side), per table and column."""
  spec = importlib.util.spec_from_file_location("tax_tables_fallback", HERE.parents[3] / "services/api/src/api/salary/tax_tables_fallback.py")
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  FALLBACK_TAX_TABLES_2026 = module.FALLBACK_TAX_TABLES_2026

  out: list[list[object]] = []
  for table, rows in FALLBACK_TAX_TABLES_2026.items():
    incomes: set[float] = {0, -1, -1500.75, 0.49, 0.5, 1, 2000.4, 2000.5, 79999.5, 80000.49, 2_000_000, 25_000_000}
    for row in rows:
      for v in (row[0] - 1, row[0], row[1], row[1] + 1):
        if v > -2:
          incomes.add(v)
    for column in range(1, 7):
      for income in sorted(incomes):
        out.append([2026, table, column, income])
  for extra in ([2026, 29, 0, 30000], [2026, 29, 7, 30000], [2026, 28, 1, 30000], [2025, 33, 1, 30000]):
    out.append(extra)
  return out


def rate(table: int, column: int, frm: int, to: int, kind: str, value: float) -> dict[str, object]:
  out: dict[str, object] = {"tableYear": 2026, "tableNumber": table, "columnNumber": column, "incomeFrom": frm, "incomeTo": to, "kind": kind}
  out["taxAmount" if kind == "amount" else "taxPercent"] = value
  return out


def rates_cases() -> list[list[object]]:
  sample = [
    rate(33, 1, 0, 2200, "amount", 0),
    rate(33, 1, 2201, 20000, "amount", 2800),
    rate(33, 1, 20001, 30000, "amount", 5600),
    rate(33, 1, 30001, 40000, "amount", 8900),
    rate(33, 1, 40001, 50000, "amount", 12500),
    rate(33, 1, 50001, 60000, "amount", 16800),
  ]
  gappy = [rate(33, 1, 1, 20000, "amount", 2800), rate(33, 1, 30000, 9999999, "percent", 35)]
  unsorted = [rate(31, 2, 80001, 9999999, "percent", 33.5), rate(31, 2, 1, 80000, "amount", 24000.5)]
  out: list[list[object]] = []
  for rates in (sample, gappy, unsorted, []):
    for table, column in ((33, 1), (33, 2), (31, 2), (99, 1)):
      for income in (-5, 0, 0.4, 1500, 2200.5, 20001, 25000, 29999.6, 30000, 59999.5, 100000, 80000.5):
        out.append([table, column, income, rates])
  return out


def percentage_cases(rng: random.Random) -> list[list[object]]:
  incomes = [40000, 33333, 41999.99, 1000, 5000, -3500.25, -100.01, -0.01, 30123.45, 41300, 0, 0.004]
  incomes += [money(rng, -5000, 200000) for _ in range(400)]
  out = []
  for income in incomes:
    for pct in (None, 20, 15.5, 25, 0.7, 30, 33.33, 0, 100):
      out.append([income, pct])
  return out


def base_cases(rng: random.Random) -> list[list[object]]:
  out = []
  for _ in range(1500):
    y = rng.choice([2024, 2026, 2037])
    m = rng.randint(1, 12)
    ps, pe = date(y, m, 1), month_end(y, m)
    inp: dict[str, object] = {
      "monthlySalary": rng.choice([42000, 30000, 0, money(rng, 1, 120000)]),
      "employmentDegree": rng.choice([100, 50, 33.3, 0]),
      "employmentStart": rng.choice([UNDEFINED, (ps + timedelta(days=rng.randint(-40, 40))).isoformat()]),
      "employmentEnd": rng.choice([UNDEFINED, None, (ps + timedelta(days=rng.randint(-10, 45))).isoformat()]),
      "periodStart": rng.choice([ps.isoformat(), ps.isoformat(), UNDEFINED]),
      "periodEnd": rng.choice([pe.isoformat(), pe.isoformat(), UNDEFINED]),
      "calculationPolicy": rng.choice([UNDEFINED, {"partial_month": "workdays"}, {"partial_month": "annual_calendar_days"}]),
    }
    out.append([inp])
  return out


def absence_day(d: date, type_: str, rng: random.Random) -> dict[str, object]:
  return {"absence_date": d.isoformat(), "absence_type": type_, "hours": rng.choice([8, 8, 8, 4, 2, 0, 10, 6.5, 1.25])}


def run_of_days(rng: random.Random, start: date, n: int, type_: str, weekdays_only: bool) -> list[dict[str, object]]:
  out = []
  d = start
  while len(out) < n:
    if not weekdays_only or d.weekday() < 5:
      out.append(absence_day(d, type_, rng))
    d += timedelta(days=rng.choice([1, 1, 1, 1, 2, 3]) if not weekdays_only else 1)
  return out


def derive_cases(rng: random.Random, n: int) -> list[list[object]]:
  types = ["sick", "sick", "sick", "vab", "parental", "unpaid_leave", "care_relative", "study"]
  out = []
  for _ in range(n):
    y, m = rng.choice([2026, 2037]), rng.randint(1, 12)
    ps, pe = date(y, m, 1), month_end(y, m)
    period: list[dict[str, object]] = []
    for _ in range(rng.randint(0, 3)):
      period += run_of_days(rng, ps + timedelta(days=rng.randint(0, 27)), rng.randint(1, 18), rng.choice(types), rng.random() < 0.6)
    period = [d for d in period if ps.isoformat() <= str(d["absence_date"]) <= pe.isoformat()]
    period.sort(key=lambda d: str(d["absence_date"]))
    lookback: list[dict[str, object]] = []
    for _ in range(rng.choice([0, 0, 1, 2, 4, 12])):
      lookback += run_of_days(rng, ps - timedelta(days=rng.randint(1, 360)), rng.randint(1, 16), "sick", rng.random() < 0.5)
    lookback = [d for d in lookback if str(d["absence_date"]) < ps.isoformat()]
    context: list[dict[str, object]] = []
    for _ in range(rng.choice([0, 1, 2])):
      before = rng.random() < 0.5
      start = ps - timedelta(days=rng.randint(1, 25)) if before else pe + timedelta(days=rng.randint(1, 10))
      context += run_of_days(rng, start, rng.randint(1, 12), rng.choice(["parental", "unpaid_leave", "sick"]), True)
    context = [d for d in context if str(d["absence_date"]) < ps.isoformat() or str(d["absence_date"]) > pe.isoformat()]
    pol = policy(rng)
    workdays = rng.choice([UNDEFINED, 5, 5, 3, 1, 2])
    if isinstance(pol, dict) and pol.get("long_leave") == "calendar_after_five_workdays" and rng.random() < 0.85:
      workdays = rng.choice([UNDEFINED, 5])
    inp: dict[str, object] = {
      "monthlySalary": rng.choice([42000, 50000, 31500, money(rng, 1000, 120000)]),
      "payrollConfig": config(rng) if rng.random() < 0.8 else {**CONFIG, "maxKarensavdragPerYear": None},
      "periodDays": period,
      "lookbackSickDates": [d["absence_date"] for d in lookback],
      "vabDaysYtd": rng.choice([0, 0, 50, 115, 119, 120, 130]),
      "parentalDaysPregnancyYtd": rng.choice([0, 0, 100, 117, 120, 200]),
      "hoursPerDay": rng.choice([UNDEFINED, 8, 8, 7.5, 4, 0, 13.34]),
      "karensPeriodsAdjustment": rng.choice([UNDEFINED, 0, 3, 9, 10]),
      "dailyDivisor": rng.choice([UNDEFINED, 21, 13, 8.67]),
      "hoursPerWeek": rng.choice([UNDEFINED, 40, 30, 20]),
      "workdaysPerWeek": workdays,
      "calculationPolicy": pol,
      "periodStart": ps.isoformat() if rng.random() < 0.9 else UNDEFINED,
      "periodEnd": pe.isoformat() if rng.random() < 0.9 else UNDEFINED,
      "contextDays": context if rng.random() < 0.8 else UNDEFINED,
    }
    if rng.random() < 0.6:
      inp["lookbackSickDays"] = lookback
    out.append([inp])
  return out


def calendar_cases(rng: random.Random, n: int) -> list[list[object]]:
  out = []
  for _ in range(n):
    y, m = rng.choice([2026, 2037, 2028]), rng.randint(1, 12)
    ps, pe = date(y, m, 1), month_end(y, m)
    if rng.random() < 0.2:
      ps = ps + timedelta(days=rng.randint(0, 14))
      pe = ps + timedelta(days=rng.randint(-2, 20))
    days: list[dict[str, object]] = []
    hours = rng.choice([8, 4, 2, 0])
    for _ in range(rng.randint(0, 3)):
      start = date(y, m, 1) + timedelta(days=rng.randint(-25, 30))
      for d in run_of_days(rng, start, rng.randint(1, 30), "parental", rng.random() < 0.8):
        d["hours"] = hours if rng.random() < 0.8 else d["hours"]
        days.append(d)
    out.append(
      [
        {
          "monthlySalary": rng.choice([50000, 42000, money(rng, 1, 90000)]),
          "hoursPerDay": rng.choice([0, -1]) if rng.random() < 0.03 else rng.choice([8, 8, 7.5, 6]),
          "dailyDivisor": 0 if rng.random() < 0.03 else rng.choice([21, 21, 13, 8.67]),
          "periodStart": ps.isoformat(),
          "periodEnd": pe.isoformat(),
          "days": days,
          "calendarFromStart": rng.choice([UNDEFINED, False, True]),
        }
      ]
    )
  return out


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  env = {**os.environ, "TZ": "UTC", "PERSONNUMMER_ENCRYPTION_KEY": ""}
  subprocess.run(["node", str(RUN), ORACLE, export, str(inputs), "--out", str(out)], check=True, env=env)


def main() -> None:
  rng = random.Random(SEED)
  SALARY.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("fallbackTables", [[]], SALARY / "tax_tables_fallback.expected.json.gz", t)
    record("lookupFallback", grid_cases(), SALARY / "tax_lookup_grid.expected.json.gz", t)
    record("lookupRates", rates_cases(), SALARY / "tax_lookup_rates.expected.json.gz", t)
    record("percentageTax", percentage_cases(rng), SALARY / "tax_percentage.expected.json.gz", t)
    record("calculateWithFallback", engine_cases(rng, 2_500), SALARY / "calculate_salary.expected.json.gz", t)
    record("baseSalary", base_cases(rng), SALARY / "monthly_base_salary.expected.json.gz", t)
    helpers = [
      [rng.choice([0, 25000, 42000, money(rng, 1, 150000)]), rng.choice([0, 1, 2, 5, 14, 20, 0.5]), CONFIG, rng.choice([21, 13, 8.67])]
      for _ in range(400)
    ]
    record("engineHelpers", helpers, SALARY / "engine_helpers.expected.json.gz", t)
    accruals = [
      [
        {
          "monthlySalary": 42000,
          "vacationRule": rng.choice(["procentregeln", "sammaloneregeln", "none", "semesterersattning"]),
          "vacationDaysPerYear": rng.choice([25, 30, 28]),
          "semestertillaggRate": rng.choice([0.0043, 0.008]),
          "vacationPayRate": rng.choice([UNDEFINED, None, 0.135]),
          "vacationBasis": money(rng, 0, 90000),
        }
      ]
      for _ in range(300)
    ]
    record("vacationAccrual", accruals, SALARY / "vacation_accrual.expected.json.gz", t)
    record("derive", derive_cases(rng, 2_500), SALARY / "derive_absence.expected.json.gz", t)
    periods = []
    for _ in range(600):
      start = date(2026, 1, 1) + timedelta(days=rng.randint(0, 300))
      dates = sorted({(start + timedelta(days=rng.randint(0, 80))).isoformat() for _ in range(rng.randint(0, 25))})
      periods.append([dates, rng.choice([UNDEFINED, None, 0, 1, 2, 3, 5, 7, 9, 2.5, "3"])])
    record("sjukloneperioder", periods, SALARY / "sjukloneperioder.expected.json.gz", t)
    record("calendarLeave", calendar_cases(rng, 2_000), SALARY / "calendar_leave.expected.json.gz", t)
    absences = [
      [rng.choice([42000, 25000, money(rng, 1, 120000)]), rng.choice([0, 1, 2, 5, 14, 20, 0.5]), rng.choice([0, 100, 119, 130]), CONFIG, rng.random() < 0.3, rng.choice([21, 13, 8.67])]
      for _ in range(500)
    ]
    record("absenceCalculator", absences, SALARY / "absence_calculator.expected.json.gz", t)
    pays = [
      [
        {
          "monthlySalary": rng.choice([42000, money(rng, 1, 120000)]),
          "vacationDaysTaken": rng.choice([0, 1, 5, 2.5, 25]),
          "vacationRule": rng.choice(["procentregeln", "sammaloneregeln", "none"]),
          "semestertillaggRate": rng.choice([0.0043, 0.008]),
          "vacationDaysPerYear": rng.choice([25, 30, 28]),
          "vacationPayRate": rng.choice([UNDEFINED, None, 0.135, 0.13]),
        }
      ]
      for _ in range(400)
    ]
    record("vacationPay", pays, SALARY / "vacation_pay.expected.json.gz", t)


if __name__ == "__main__":
  main()
