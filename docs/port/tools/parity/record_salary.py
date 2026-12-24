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
| mask_personnummer_in_text.expected.json.gz    | src/lib/salary/personnummer-format.ts#maskPersonnummerInText | api.salary.personnummer.mask_personnummer_in_text       |
| format_personnummer.expected.json.gz          | src/lib/salary/personnummer-format.ts#formatPersonnummer     | api.salary.personnummer.format_personnummer             |
| extract_last4.expected.json.gz                | src/lib/salary/personnummer-format.ts#extractLast4           | api.salary.personnummer.extract_last4                   |
| extract_birth_date.expected.json.gz           | src/lib/salary/personnummer-format.ts#extractBirthDate       | api.salary.personnummer.extract_birth_date              |
| calculate_age.expected.json.gz                | src/lib/salary/personnummer-format.ts#calculateAge           | api.salary.personnummer.calculate_age                   |
| calculate_age_at_year_start.expected.json.gz  | src/lib/salary/personnummer-format.ts#calculateAgeAtYearStart| api.salary.personnummer.calculate_age_at_year_start     |
| expand_personnummer_to_12.expected.json.gz    | src/lib/salary/personnummer-format.ts#expandPersonnummerTo12 | api.salary.personnummer.expand_personnummer_to_12       |
| line_item_account.expected.json.gz            | src/lib/salary/account-mapping.ts#lineItemAccount            | api.salary.account_mapping.line_item_account            |
| split_vacation_liability_change.expected.json.gz | src/lib/salary/account-mapping.ts#splitVacationLiabilityChange | api.salary.account_mapping.split_vacation_liability_change |
| pain001.expected.json.gz                      | parity:salary_payment_oracle.ts#pain001At (generatePain001)  | api.salary.payment.pain001_generator.generate_pain001   |
| bg_lb.expected.json.gz                        | parity:salary_payment_oracle.ts#bgLbAt (generateBgLb)        | api.salary.payment.bg_lb_generator.generate_bg_lb       |
| bg_lb_tax_payment.expected.json.gz            | parity:salary_payment_oracle.ts#bankgiroPaymentBgLbAt        | api.salary.payment.bg_lb_generator.generate_bankgiro_payment_bg_lb |
| utbetalningsnummer.expected.json.gz           | src/lib/salary/payment/bg-lb-generator.ts#utbetalningsnummer | api.salary.payment.bg_lb_generator.utbetalningsnummer   |
| effective_net_payout.expected.json.gz         | src/lib/salary/payment/effective-net.ts#effectiveNetPayout   | api.salary.payment.effective_net.effective_net_payout_double |
| resolve_taxable_benefits.expected.json.gz     | src/lib/salary/benefit-payments.ts#resolveTaxableBenefits    | api.salary.benefit_payments.resolve_taxable_benefits    |
| salary_run_entry_lines.expected.json.gz       | parity:salary_entries_oracle.ts#salaryRunEntryLines          | api.salary.salary_entries.build_salary_run_entry_lines  |
| agi_xml.expected.json.gz                      | parity:salary_declarations_oracle.ts#agiXmlAt (generateAGIXml) | api.salary.agi.xml_generator.generate_agi_xml         |
| individuppgifter_snapshot.expected.json.gz    | parity:salary_declarations_oracle.ts#individuppgifterSnapshot | api.salary.agi.xml_generator.build_individuppgifter_snapshot |
| declared_avgifter_*.expected.json.gz          | src/lib/salary/declared-avgifter.ts (each export)            | api.salary.declared_avgifter                            |
| agi_reporting_period, agi_period_*            | src/lib/salary/agi/reporting-period.ts (each export)         | api.salary.agi.reporting_period                         |
| work_schedule_*.expected.json.gz              | src/lib/salary/work-schedule.ts (each export)                | api.salary.work_schedule                                |
| vacation_pay_rate_*.expected.json.gz          | src/lib/salary/vacation-pay-rate.ts (each export)            | api.salary.vacation_pay_rate                            |
| pain001_transaction_id.expected.json.gz       | src/lib/salary/payment/pain001-generator.ts#pain001TransactionId | api.salary.payment.pain001_generator.pain001_transaction_id |

The payment files are byte-exact: the generators run with the clock frozen (salary_payment_oracle.ts), the recorded
string is the whole file, and the LB's luhnCheckDigit is purchasing's (the Python test fakes the stub with the TS
translation in api.tests.tenancy.owner_fakes).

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
    [
      {
        "employeeId": "emp-1",
        "baseHourlyRate": 200,
        "workedDays": [{"work_date": "2026-07-01", "hours": 8, "start_time": "22:00:00", "end_time": "06:00:00"}],
        "rules": [night],
      }
    ],
    [
      {
        "employeeId": "emp-1",
        "baseHourlyRate": 200,
        "workedDays": [{"work_date": "2026-06-19", "hours": 8, "start_time": "08:00", "end_time": "16:00"}],
        "rules": [night, holiday],
      }
    ],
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


def priced_rule(rng: random.Random, i: int, employee_ids: list[str]) -> dict[str, object]:
  """A rule in one of the three amount forms (f55bc8614), some valid only part of the date range."""
  form = rng.choice(["percent_of_hourly", "monthly_divisor", "sek_per_hour"])
  bounds = sorted((HOLIDAY_FROM + timedelta(days=rng.randint(0, (HOLIDAY_TO - HOLIDAY_FROM).days))).isoformat() for _ in range(2))
  return {
    **rule(rng, i, employee_ids),
    "amount_form": form,
    "premium_percent": rng.choice([25, 50, 70, 33.3]) if form == "percent_of_hourly" else None,
    "monthly_divisor": rng.choice([94, 72, 600, 400, 150.5]) if form == "monthly_divisor" else None,
    "sek_per_hour": rng.choice([25, 62.55, 117.215]) if form == "sek_per_hour" else None,
    "hourly_divisor": rng.choice([None, 175, 173.33]) if form == "percent_of_hourly" else None,
    "valid_from": rng.choice([None, bounds[0]]),
    "valid_to": rng.choice([None, bounds[1]]),
  }


def priced_premium_cases(rng: random.Random, n: int) -> list[list[object]]:
  employee_ids = ["emp-1", "emp-2", "emp-3"]
  out: list[list[object]] = []
  while len(out) < n:
    full_time = rng.choice([28_000, 35_750, 41_333.33])
    out.append(
      [
        {
          "employeeId": rng.choice(employee_ids),
          "baseHourlyRate": rng.choice([150, 187.5, 212.34]),
          "monthlySalary": rng.choice([None, {"fullTime": full_time, "actual": rng.choice([full_time, full_time / 2])}]),
          "workedDays": [worked_day(rng) for _ in range(rng.randint(1, 10))],
          "rules": [priced_rule(rng, i, employee_ids) for i in range(rng.randint(1, 6))],
        }
      ]
    )
  return out


def pnr_corpus(rng: random.Random, n: int) -> list[str]:
  out = ["", "199001011234", "19900101-1234", "900101-1234", "9001011234", "199001611234", "abc", "1990-01-01 12 34", "12345678"]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.5:
      out.append(
        f"{rng.choice(['19', '20'])}{digits(rng, 2)}{rng.randint(1, 12):02d}{rng.randint(1, 31) + rng.choice([0, 0, 60]):02d}{rng.choice(['-', '', '+'])}{digits(rng, 4)}"
      )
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
    out.append(
      f"{rng.choice(['19', '20'])}{digits(rng, 2)}{rng.randint(1, 12):02d}{rng.randint(1, 31) + rng.choice([0, 0, 60]):02d}{rng.choice(['-', ''])}{digits(rng, 4)}"
    )
  return out


NAMES = [
  "Anna Andersson",
  "Åsa Öberg",
  "Björn Ärlig",
  "Zoë & Co <AB>",
  "O'Brien \"Jr\"",
  "Li 李",
  "Emoji 😀 Person",
  "Tab\tNy\nRad",
  "Mycket Långt Namn Som Inte Får Plats I Fältet Alls",
  "",
  "Ünïcödé Ñame",
  "Non\u00a0Break\u00adSoft\u007fDel\u0080C1",
]
# (clearing, account) pairs: payable shapes (4-digit, Swedbank 5-digit, 11-digit with the clearing repeated,
# hyphens and spaces) and refused ones (the generators throw a PayeeAccountError naming the payee).
ACCOUNTS = [
  ("6000", "123456789"),
  ("1234", "567890"),
  ("8327-9", "9612345678"),
  ("81059", "9698765432"),
  ("3300", "1234567890"),
  ("5037", "50371234567"),
  ("8000 2", "12 345 678"),
  ("9500", "12345"),
  ("12", "123456"),
  ("5037", "96123456789"),
  ("6000", "1234"),
  ("abcd", "123456"),
]


def employee(rng: random.Random, i: int, payee: bool) -> dict[str, object]:
  clearing, account = rng.choice(ACCOUNTS[:8]) if rng.random() < 0.93 else rng.choice(ACCOUNTS)
  net = rng.choice([20000, 31250.5, 0.1, 0.2, 1.005, 2.675, 0, -100, 15333.33, 99999.995, rng.randint(1, 10**7) / 100])
  out: dict[str, object] = {
    "name": rng.choice(NAMES) if rng.random() < 0.6 else f"Anställd {i}",
    "clearingNumber": clearing,
    "bankAccountNumber": account,
    "netSalary": net,
  }
  if payee:
    out["payeeNumber"] = i + 1 if rng.random() < 0.95 else rng.choice([0, -1, 100000, 1.5, 99999, 7])
  return out


def pain001_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  nows = ["2026-04-24T08:15:30.123Z", "2026-12-31T23:59:59.999Z", "2027-01-01T00:00:00.000Z"]
  while len(out) < n:
    company: dict[str, object] = {
      "name": rng.choice(["Testbolaget AB", "Åkeri & Söner <AB>", "Bolag \"citat\" AB", "😀 AB"]),
      "orgNumber": rng.choice(["556000-0000", "5560000000", "", "16 556000-0000", "abc"]),
      "iban": rng.choice(["SE4550000000058398257466", "SE45 5000 0000 0583 9825 7466"]),
      "bic": rng.choice(["HANDSESS", "NDEASESS", "ESSE<SESS", "dabasesx xxx", "SWEDSESS"]),
    }
    if rng.random() < 0.5:
      company["city"] = rng.choice(["Uppsala", " Malmö ", "  ", "", None, "S:t Olof & Co"])
    if company["bic"] == "SWEDSESS" and rng.random() < 0.8:
      company["swedbank"] = {"signerId": "260637712ORI0003", "corporatePayId": "260637712CPO0001"}
    elif rng.random() < 0.2:
      company["swedbank"] = None
    if company["bic"] == "NDEASESS" and rng.random() < 0.6:
      company["nordeaSignerId"] = "NB10000123456"
      if rng.random() < 0.7:
        company["nordeaAgreementId"] = "NB123456"
    msg = rng.choice(["ACCOUNTED-5560000000-2026-04", "GNUBOK-5560000000-2026-04", "X" * 40, "A&B-2026", "ACCOUNTED-undefined-2026-12"])
    emps = [employee(rng, i, False) for i in range(rng.randint(0, 8))]
    for emp in emps:
      if rng.random() < 0.4:
        emp["city"] = rng.choice(["Arboga", "Åre", None, "  ", "Łódź"])
    out.append(
      [
        rng.choice(nows),
        company,
        emps,
        {"messageId": msg, "paymentDate": rng.choice(["2026-04-24", "2026-04-27", "2026-04-07", "2026-12-28", "2027-01-04"]), "periodLabel": "2026-04"},
      ]
    )
  return out


# The second is the next day on the Swedish calendar, which dates the file.
LB_NOWS = ["2026-04-24T08:15:30.123Z", "2026-12-31T23:59:59.999Z"]


def bg_lb_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  while len(out) < n:
    company = {
      "name": "Testbolaget AB",
      "senderBankgiro": rng.choice(["5050-1055", "50501055", "123-4567", "1234567", "12345", "5050 1055", "123456789", "abc"]),
    }
    emps = [employee(rng, i, True) for i in range(rng.randint(0, 8))]
    if emps and rng.random() < 0.05:
      emps.append({**emps[0], "name": "Dubblett"})
    date = rng.choice(["2026-04-24", "2026-09-25", "2026-4-24", "20260424"]) if rng.random() < 0.1 else rng.choice(["2026-04-24", "2026-09-25"])
    out.append([rng.choice(LB_NOWS), company, emps, {"paymentDate": date, "periodLabel": rng.choice(["2026-04", "2026-09", "Q3 år 2026 ÅÄÖ 😀"])}])
  return out


def tax_payment_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  while len(out) < n:
    company = {"name": "Testbolaget AB", "senderBankgiro": rng.choice(["5050-1055", "123-4567", "12"])}
    payment: dict[str, object] = {
      "receiverBankgiro": rng.choice(["5050-1055", "50501055", "1"]),
      "ocr": rng.choice(["16556000000012", "1234-5678", "0055", "", "1" * 25, "1" * 26, "abc123"]),
      "amount": rng.choice([12345.67, 0.1, 1.005, 100000, 0, rng.randint(1, 10**8) / 100]),
    }
    if rng.random() < 0.5:
      payment["receiverName"] = rng.choice(["Skatteverket", "Ett väldigt långt mottagarnamn", "😀"])
    out.append([rng.choice(LB_NOWS), company, payment, {"paymentDate": "2026-04-12", "periodLabel": "2026-04"}])
  return out


BENEFIT_TYPES = ["benefit_car", "benefit_housing", "benefit_meals", "benefit_wellness", "benefit_bike", "benefit_other"]


def benefit_line_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [[[]], [[{"itemType": "benefit_car", "amount": 6664}, {"itemType": "net_deduction_benefit_payment", "amount": -6664}]]]
  # Which benefit a payment names (crm#1492), from its own generator so the other fixtures keep their inputs.
  naming = random.Random(SEED + 1)
  while len(out) < n:
    lines = []
    kinds = rng.sample(BENEFIT_TYPES, rng.choice([1, 1, 1, 2]))
    for _ in range(rng.randint(0, 6)):
      pick = rng.random()
      if pick < 0.45:
        lines.append({"itemType": rng.choice(kinds), "amount": rng.choice([6664, 2480, 0.1, 0.2, 1.005, 0, -50, rng.randint(1, 10**6) / 100])})
      elif pick < 0.8:
        lines.append(
          {"itemType": "net_deduction_benefit_payment", "amount": rng.choice([-6664, -2000, -9000, -0.1, -1.005, 100, 0, -rng.randint(1, 10**6) / 100])}
        )
      else:
        lines.append({"itemType": rng.choice(["gross_deduction_pension", "monthly_salary", "net_deduction_other"]), "amount": money(rng)})
    for line in lines:
      if line["itemType"] == "net_deduction_benefit_payment" and naming.random() < 0.5:
        line["benefitType"] = naming.choice([kinds[0].removeprefix("benefit_"), kinds[-1].removeprefix("benefit_"), "car", "other", "unknown", None])
    out.append([lines])
  # Several benefit types, each with a payment of its own, and now and then an unnamed one beside them.
  for _ in range(200):
    lines = []
    for kind in naming.sample(BENEFIT_TYPES, naming.choice([2, 2, 3])):
      lines.append({"itemType": kind, "amount": naming.randint(1, 10**6) / 100})
      lines.append({"itemType": "net_deduction_benefit_payment", "amount": -naming.randint(1, 10**6) / 100, "benefitType": kind.removeprefix("benefit_")})
    if naming.random() < 0.2:
      lines.append({"itemType": "net_deduction_benefit_payment", "amount": -naming.randint(1, 10**6) / 100})
    naming.shuffle(lines)
    out.append([lines])
  return out


ENTRY_ITEM_TYPES = [
  "monthly_salary",
  "hourly_salary",
  "overtime_50",
  "ob_night",
  "bonus",
  "sick_day2_14",
  "vacation",
  "semesterersattning",
  "gross_deduction_pension",
  "gross_deduction_other",
  "benefit_car",
  "benefit_meals",
  "net_deduction_union",
  "net_deduction_advance",
  "net_deduction_benefit_payment",
  "expense_reimbursement",
  "traktamente_taxfree",
  "mileage_taxfree",
  "oresavrundning",
  "correction",
  "other",
]
NET_DEDUCTION_TYPES = {"net_deduction_union", "net_deduction_advance", "net_deduction_benefit_payment", "net_deduction_other"}
GROSS_DEDUCTION_TYPES = {"gross_deduction_pension", "gross_deduction_other", "sick_day2_14"}
DIMENSION_BAGS: list[object] = [None, None, {}, {"1": "100"}, {"1": "200"}, {"1": "100", "6": "P1"}, {"6": "P1"}, {"1": ""}, {"1": "bad code with spaces"}]


def entry_amount(rng: random.Random) -> object:
  return rng.choice([0, 0.5, 0.01, 1.005, 2.675, 30000.99, 51158, 16073.84, 12268, -100, -1.005]) if rng.random() < 0.3 else rng.randint(1, 8_000_000) / 100


def roster_row(rng: random.Random, i: int) -> dict[str, object]:
  gross = rng.choice([51158, 30000.99, 25000, 0, 42000.5, rng.randint(0, 9_000_000) / 100])
  tax = rng.choice([12268, 0, 6000.25, rng.randint(0, 3_000_000) / 100])
  rate = rng.choice([0.3142, 0.1021, 0.2081, 0.3142, 0, 0.2632])
  lines = []
  for _ in range(rng.randint(0, 6)):
    item = rng.choice(ENTRY_ITEM_TYPES)
    amount = entry_amount(rng)
    if item in NET_DEDUCTION_TYPES or item in GROSS_DEDUCTION_TYPES:
      amount = -abs(amount) if isinstance(amount, float | int) else amount
    line = {
      "item_type": item,
      "amount": amount,
      "account_number": rng.choice([None, None, None, "7210", "7385", "2794", "7331"]),
      "is_net_deduction": item in NET_DEDUCTION_TYPES,
      "is_gross_deduction": item in GROSS_DEDUCTION_TYPES,
    }
    if item == "net_deduction_benefit_payment":
      line["benefit_type"] = rng.choice([None, "car", "housing", "meals", "bike", "wellness", "other"])
    lines.append(line)
  if rng.random() < 0.1:
    lines.append({"item_type": "text", "amount": 0, "account_number": None, "is_net_deduction": False, "is_gross_deduction": False})
  row: dict[str, object] = {
    "employee_id": f"emp-{i}",
    "gross_salary": gross,
    "tax_withheld": tax,
    "net_salary": rng.choice([38890, 24000.74, 0, rng.randint(0, 6_000_000) / 100]),
    "avgifter_amount": rng.choice([16073.84, 0, 9426.31, rng.randint(0, 3_000_000) / 100]),
    "avgifter_basis": rng.choice([gross, gross, 0, 51158, 30000.99]),
    "avgifter_rate": rate,
    "avgifter_category": rng.choice(["standard", "reduced_65plus", "youth", None, "vaxa_stod", "exempt"]),
    "vacation_accrual": rng.choice([0, 0, 4093.12, 0.004, rng.randint(0, 800_000) / 100]),
    "vacation_accrual_avgifter": rng.choice([0, 0, 1286.06, rng.randint(0, 300_000) / 100]),
    "employee": {
      "employment_type": rng.choice(["employee", "employee", "company_owner", "board_member", None]),
      "personnel_category": rng.choice(["tjansteman", "arbetare", "arbetare", None]),
      "default_dimensions": rng.choice(DIMENSION_BAGS),
      "f_skatt_status": rng.choice([None, None, None, "f_skatt", "a_skatt"]),
    },
    "line_items": lines,
  }
  if rng.random() < 0.4:
    # A consistent row (the calculation's own output): the öre-exact cost of its underlag, so the 2731/3740 split
    # takes the declared path rather than the divergent-data fallback.
    row["avgifter_basis"] = gross
    row["avgifter_amount"] = round(gross * rate, 2)
  if rng.random() < 0.15:
    row["tax_withheld_override"] = rng.choice([12000, 0, 5000.5])
  if rng.random() < 0.1:
    row["avgifter_amount_override"] = rng.choice([16000, 0, 9999.99])
  if rng.random() < 0.05:
    row["avgifter_basis"] = UNDEFINED
  return row


def entry_line_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  while len(out) < n:
    params = rng.choice(
      [
        {"slpRate": 0.2426, "avgifterTotal": 0.3142},
        {"slpRate": 0.2426, "avgifterTotal": 0.3142, "avgifterYouthSalaryCap": 25000},
        {"slpRate": 0.2426, "avgifterTotal": 0.3142, "salary_regional_support": True},
        {"avgifterTotal": 0.3142},
        None,
      ]
    )
    run = {
      "id": "run-1",
      "period_year": 2026,
      "period_month": rng.randint(1, 12),
      "payment_date": "2026-07-25",
      "voucher_series": "A",
      "total_gross": 0,
      "total_tax": 0,
      "total_net": 0,
      "total_avgifter": 0,
      "total_vacation_accrual": 0,
      "calculation_params": params,
    }
    out.append([run, [roster_row(rng, i) for i in range(rng.randint(1, 5))], rng.choice(["1930", "1930", "1931", "1940"])])
  return out


AGI_ORGS = ["556123-4567", "5561234567", "165561234567", "196904206942", "19690420-6942", "556123 4567", "1234567890", "", "abc", "5541234567", "16556123456"]
AGI_PNRS = ["199001011234", "200012319876", "196904206942", "raw:not-a-ciphertext"]
AGI_HOURS: list[object] = [8, 4, 4.5, 7.25, 0, 0.004, 0.005, 25, 24, 1.255, 2.675, 0.1, {"$num": "NaN"}]


AGI_AMOUNTS: list[object] = [0, 0.4, 0.5, 1.5, 2.5, -0.5, -3, 48000, 96000.49, 96000.5, 13328, 1234.565, {"$num": "-0"}]


def agi_amount(rng: random.Random) -> object:
  return rng.choice(AGI_AMOUNTS) if rng.random() < 0.4 else rng.randint(0, 10**8) / 100


def agi_employee(rng: random.Random, i: int) -> dict[str, object]:
  emp: dict[str, object] = {
    "personnummer": rng.choice(AGI_PNRS[:3]) if rng.random() < 0.97 else rng.choice(["raw:not-a-ciphertext", UNDEFINED]),
    "specificationNumber": rng.choice([i + 1, 570]) if rng.random() < 0.97 else rng.choice([0, 1.5, -1]),
    "grossSalary": agi_amount(rng),
    "taxWithheld": agi_amount(rng),
    "avgifterBasis": agi_amount(rng),
  }
  if rng.random() < 0.1:
    emp["removed"] = True
  if rng.random() < 0.4:
    emp["underlag"] = rng.choice(["arbetsgivaravgifter", "egenavgifter", "ej_socialavgifter", UNDEFINED])
  for key in ("benefitCar", "benefitFuel", "benefitOther"):
    if rng.random() < 0.3:
      emp[key] = agi_amount(rng) if rng.random() < 0.8 else 0
  for key in ("mileageAllowancePaid", "traktamentePaid"):
    if rng.random() < 0.2:
      emp[key] = rng.choice([True, False])
  if rng.random() < 0.25:
    emp["housingBenefit"] = rng.choice(["smahus", "ej_smahus"])
  if rng.random() < 0.2:
    emp["benefitsAdjusted"] = rng.choice([True, False])
  if rng.random() < 0.35:
    emp["absenceEvents"] = [
      {
        "date": f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
        "type": rng.choice(["vab", "parental"]),
        "hours": rng.choice(AGI_HOURS),
        "specifikationsnummer": rng.randint(1, 9),
      }
      for _ in range(rng.randint(0, 4))
    ]
  return emp


def agi_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  nows = ["2026-11-20T12:00:00.000Z", "2026-02-01T08:30:15.123Z"]
  while len(out) < n:
    company = {
      "orgNumber": rng.choice(AGI_ORGS) if rng.random() < 0.1 else rng.choice(AGI_ORGS[:5]),
      "entityType": rng.choice(["aktiebolag", "enskild_firma"]),
      "companyName": rng.choice(NAMES[:6]),
      "periodYear": rng.choice([2026, 2026, 2026, 2025, 2025, 2024, 2018]) if rng.random() < 0.97 else rng.choice([2017, 2026.5]),
      "periodMonth": rng.choice([1, 2, 7, 9, 12, 12, 0, 13]) if rng.random() < 0.05 else rng.randint(1, 12),
      "contactName": rng.choice(NAMES) if rng.random() < 0.97 else "  ",
      "contactPhone": rng.choice(["0701234567", "+46 70-123 45 67"]) if rng.random() < 0.97 else "",
      "contactEmail": rng.choice(["agi@test.se", "a&b@test.se"]) if rng.random() < 0.97 else "",
    }
    totals = {"totalTax": agi_amount(rng), "totalAvgifterBasis": agi_amount(rng), "totalAvgifterAmount": agi_amount(rng), "avgifterByCategory": {}}
    if rng.random() < 0.3:
      totals["regionalSupport"] = rng.choice([None, {"underlag": rng.randint(0, 200_000), "deduction": rng.choice([0, 1, 6000, 7100])}])
    employees = [agi_employee(rng, i) for i in range(rng.randint(0, 5))]
    out.append([rng.choice(nows), company, employees, totals, rng.choice([False, True])])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  # The AGI Programnamn is the product name lowercased: recorded under Fortknox's branding.
  # A localhost Supabase URL lets the personnummer helpers use their dev key (required since f55bc8614).
  env = {**os.environ, "TZ": "UTC", "NEXT_PUBLIC_BRANDING_APP_NAME": "Fortknox", "NEXT_PUBLIC_SUPABASE_URL": "http://localhost:54321"}
  # The react-server condition, as Next.js resolves the `server-only` modules salary-entries.ts imports.
  subprocess.run(["node", str(RUN), "--conditions", "react-server", module, export, str(inputs), "--out", str(out)], check=True, env=env)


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
    # One day past the range: a shift over midnight is judged on the next day too.
    days = [(HOLIDAY_FROM + timedelta(days=i)).isoformat() for i in range((HOLIDAY_TO - HOLIDAY_FROM).days + 2)]
    record("src/lib/tax/swedish-holidays.ts", "isSwedishHolidayISO", [[d] for d in days], SALARY / "is_swedish_holiday_iso.expected.json.gz", t)
    # The amount forms draw from a generator of their own, so the fixtures below keep their cases.
    premiums = [*premium_cases(rng, 1_500), *priced_premium_cases(random.Random(SEED + 1), 1_000)]
    record("src/lib/salary/shift-premium-engine.ts", "computePremiumLines", premiums, SALARY / "compute_premium_lines.expected.json.gz", t)

    fmt = "src/lib/salary/personnummer-format.ts"
    corpus = pnr_corpus(rng, 2_000)
    record_masks(t)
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
    record_pain001(t)
    record_bg_lb(t)
    payee_numbers: list[list[object]] = [[v] for v in (1, 7, 18, 99999, 100000, 0, -1, 1.5, 12345, {"$num": "NaN"}, 5e-324)]
    payee_numbers += [[rng.randint(1, 99999)] for _ in range(300)]
    record("src/lib/salary/payment/bg-lb-generator.ts", "utbetalningsnummer", payee_numbers, SALARY / "utbetalningsnummer.expected.json.gz", t)
    nets = []
    for _ in range(600):
      row: dict[str, object] = {"net_salary": money(rng), "tax_withheld": money(rng)}
      pick = rng.random()
      if pick < 0.4:
        row["tax_withheld_override"] = money(rng)
      elif pick < 0.6:
        row["tax_withheld_override"] = None
      nets.append([row])
    record("src/lib/salary/payment/effective-net.ts", "effectiveNetPayout", nets, SALARY / "effective_net_payout.expected.json.gz", t)
    tx_ids = [[m, i] for m in ("ACCOUNTED-5560000000-2026-04", "X" * 40, "", "A") for i in (0, 1, 9, 99, 9999, 10000)]
    record("src/lib/salary/payment/pain001-generator.ts", "pain001TransactionId", tx_ids, SALARY / "pain001_transaction_id.expected.json.gz", t)
    record(
      "src/lib/salary/benefit-payments.ts", "resolveTaxableBenefits", benefit_line_cases(rng, 1_500), SALARY / "resolve_taxable_benefits.expected.json.gz", t
    )
    record_accounts(t)
    # Fixtures added after the first recording draw from their own seeded stream, so adding one never reshuffles
    # the inputs (and so the bytes) of the fixtures above.
    record_booking(t)


def record_accounts(t: Path) -> None:
  """The account resolver and the 7090/7290 split (recorded at f55bc8614 by salary.delta.12)."""
  module = "src/lib/salary/account-mapping.ts"
  rng = random.Random(f"{SEED}:accounts")
  contexts = [
    {"employmentType": employment, "personnelCategory": category}
    for employment in ("employee", "company_owner", "board_member", "contractor")
    for category in ("tjansteman", "arbetare", None)
  ]
  record(module, "lineItemAccount", [[i, c] for i in LINE_ITEM_TYPES for c in contexts], SALARY / "line_item_account.expected.json.gz", t)

  def amount(top: int) -> float:
    return rng.choice([rng.randint(0, top * 100) / 100, rng.randint(0, top), rng.uniform(0, top)])

  splits: list[list[object]] = []
  for _ in range(1_500):
    roster = [
      {"account": rng.choice(["7090", "7290"]), "liability": rng.choice([1, 1, 1, 0, -1]) * amount(80_000)}
      for _ in range(rng.randint(0, 6))
    ]
    splits.append([roster, rng.choice([1, 1, -1]) * amount(50_000)])
  record(module, "splitVacationLiabilityChange", splits, SALARY / "split_vacation_liability_change.expected.json.gz", t)


def record_masks(t: Path) -> None:
  """The personnummer display forms (recorded at f55bc8614 by salary.delta.07): one value, and every one in a text."""
  fmt = "src/lib/salary/personnummer-format.ts"
  rng = random.Random(f"{SEED}:masks")
  corpus = pnr_corpus(rng, 2_000)
  record(fmt, "maskPersonnummer", [[v] for v in [*corpus, None]], SALARY / "mask_personnummer.expected.json.gz", t)
  glue = [" ", ", ", "-", "", ".", "\n", " och ", "å", "٣", " 165560000000 ", " 556000-0000 ", "1"]
  texts = ["".join(rng.choice(glue) + rng.choice(corpus) for _ in range(rng.randint(1, 4))) + rng.choice(glue) for _ in range(2_000)]
  record(fmt, "maskPersonnummerInText", [[v] for v in texts], SALARY / "mask_personnummer_in_text.expected.json.gz", t)


def record_pain001(t: Path) -> None:
  """The salary pain.001 (re-recorded at f55bc8614 by salary.delta.07): the common form, Swedbank's MIG 2.0, Nordea's ids
  and Danske Bank's full BBAN."""
  cases = pain001_cases(random.Random(f"{SEED}:pain001"), 600)
  record("parity:salary_payment_oracle.ts", "pain001At", cases, SALARY / "pain001.expected.json.gz", t)


def record_bg_lb(t: Path) -> None:
  """The Bankgirot LB files (re-recorded at f55bc8614 by salary.delta.14): the write date on the Swedish calendar, the tax
  payment's OCR left-justified and blank-filled."""
  oracle = "parity:salary_payment_oracle.ts"
  record(oracle, "bgLbAt", bg_lb_cases(random.Random(f"{SEED}:bg-lb"), 600), SALARY / "bg_lb.expected.json.gz", t)
  taxes = tax_payment_cases(random.Random(f"{SEED}:bg-lb-tax"), 200)
  record(oracle, "bankgiroPaymentBgLbAt", taxes, SALARY / "bg_lb_tax_payment.expected.json.gz", t)


def record_agi(t: Path) -> None:
  """The AGI generator (re-recorded at f55bc8614 by salary.delta.05)."""
  agi_rng = random.Random(f"{SEED}:agi")
  record("parity:salary_declarations_oracle.ts", "agiXmlAt", agi_cases(agi_rng, 800), SALARY / "agi_xml.expected.json.gz", t)
  snapshots = [[[agi_employee(agi_rng, i) for i in range(agi_rng.randint(0, 4))]] for _ in range(200)]
  record("parity:salary_declarations_oracle.ts", "individuppgifterSnapshot", snapshots, SALARY / "individuppgifter_snapshot.expected.json.gz", t)


def record_run_entry_lines(t: Path) -> None:
  """The four vouchers' lines (re-recorded at f55bc8614 by salary.delta.09): the wage accounts per personnel category,
  a benefit payment on its benefit's account, text rows and the regionalt stöd avdrag."""
  cases = entry_line_cases(random.Random(f"{SEED}:booking"), 1_000)
  record("parity:salary_entries_oracle.ts", "salaryRunEntryLines", cases, SALARY / "salary_run_entry_lines.expected.json.gz", t)


def record_booking(t: Path) -> None:
  record_run_entry_lines(t)
  record_agi(t)
  da = "src/lib/salary/declared-avgifter.ts"
  da_rng = random.Random(f"{SEED}:declared-avgifter")
  da_rates: list[object] = [0.3142, 0.3142, 0.1021, 0.2081, 0.2032, 0.1549, 0, 0.3142000001, 0.10215, 0.2082, 0.2083]
  da_categories: list[object] = ["standard", "reduced_65plus", "youth", "vaxa_stod", "exempt", None, UNDEFINED]
  da_params: list[object] = [
    {"standardRate": 0.3142, "youthCap": None, "vaxaCap": None},
    {"standardRate": 0.3142, "youthCap": 25000, "vaxaCap": None},
    {"standardRate": 0.3142, "youthCap": 25000.5, "vaxaCap": 35000},
    {"standardRate": 0.3142, "youthCap": None, "vaxaCap": 35000},
    {"standardRate": 0.2, "youthCap": 0, "vaxaCap": None},
  ]

  def da_row(override: bool) -> dict[str, object]:
    row: dict[str, object] = {
      "basis": da_rng.choice([0, 30000.99, 51158, 25000, 24999.99, 40000.5, -100, da_rng.randint(0, 9_000_000) / 100]),
      "rate": da_rng.choice(da_rates),
      "category": da_rng.choice(da_categories),
    }
    if override and da_rng.random() < 0.3:
      row["overrideAmount"] = da_rng.choice([5000, 0, 9999.99, 1234.5, da_rng.randint(0, 3_000_000) / 100])
    elif override and da_rng.random() < 0.2:
      row["overrideAmount"] = None
    return row

  da_cases = [[[da_row(False) for _ in range(da_rng.randint(0, 6))], da_rng.choice(da_params)] for _ in range(800)]
  record(da, "computeDeclaredAvgifter", da_cases, SALARY / "declared_avgifter_compute.expected.json.gz", t)
  da_hybrid = [[[da_row(True) for _ in range(da_rng.randint(0, 6))], da_rng.choice(da_params)] for _ in range(800)]
  record(da, "computeDeclaredAvgifterWithOverrides", da_hybrid, SALARY / "declared_avgifter_with_overrides.expected.json.gz", t)
  calc_params: list[object] = [
    None,
    UNDEFINED,
    {},
    {"avgifterTotal": 0.3142},
    {"avgifterTotal": 0.2, "avgifterYouthSalaryCap": 25000, "avgifterVaxaStodCap": 35000},
    {"avgifterTotal": "0.3142", "avgifterYouthSalaryCap": None},
    {"avgifterTotal": {"$num": "NaN"}, "avgifterVaxaStodCap": {"$num": "Infinity"}},
    {"avgifterTotal": True},
  ]
  record(da, "resolveDeclaredAvgifterParams", [[c] for c in calc_params], SALARY / "declared_avgifter_params.expected.json.gz", t)
  record(
    da,
    "reportingCategory",
    [[{"rate": r, "category": c}] for r in da_rates for c in da_categories],
    SALARY / "declared_avgifter_reporting_category.expected.json.gz",
    t,
  )
  rp = "src/lib/salary/agi/reporting-period.ts"
  run_rows: list[object] = []
  for pd in [
    None,
    UNDEFINED,
    "2026-09-25",
    "2026-08-31",
    "2027-01-05",
    "2026-13-01",
    "2026-00-10",
    "26-09-25",
    "2026-9-25",
    "2026-09",
    "x2026-09-25",
    20260925,
  ]:
    for py, pm in [(2026, 8), (2026, 9), (2026, 12)]:
      run_rows.append({"payment_date": pd, "period_year": py, "period_month": pm})
  record(rp, "agiReportingPeriod", [[r] for r in run_rows], SALARY / "agi_reporting_period.expected.json.gz", t)
  record(rp, "agiPeriodDiffersFromRunPeriod", [[r] for r in run_rows], SALARY / "agi_period_differs.expected.json.gz", t)
  periods = [{"periodYear": y, "periodMonth": m} for y in (2026, 2018, 999) for m in (1, 9, 10, 12)]
  record(rp, "formatAgiPeriodCompact", [[x] for x in periods], SALARY / "agi_period_compact.expected.json.gz", t)
  record(rp, "formatAgiPeriodDashed", [[x] for x in periods], SALARY / "agi_period_dashed.expected.json.gz", t)
  ws = "src/lib/salary/work-schedule.ts"
  ws_rng = random.Random(f"{SEED}:work-schedule")
  hours: list[object] = [None, UNDEFINED, 40, 0, -5, 37.5, 38.25, 20, 4, 30, 32, 16.5, 7.6, 1, 168, "40", "abc", {"$num": "NaN"}]
  days: list[object] = [None, UNDEFINED, 5, 0, -1, 4, 3, 1, 2.5, 6, 7, "5"]
  record(
    ws,
    "hourlyDivisor",
    [[h] for h in hours if not isinstance(h, str)] + [[ws_rng.randint(1, 8000) / 100] for _ in range(300)],
    SALARY / "work_schedule_hourly_divisor.expected.json.gz",
    t,
  )
  record(
    ws,
    "dailyDivisor",
    [[d] for d in days if not isinstance(d, str)] + [[ws_rng.randint(1, 700) / 100] for _ in range(200)],
    SALARY / "work_schedule_daily_divisor.expected.json.gz",
    t,
  )
  pairs = [[h, d] for h in hours for d in days] + [[ws_rng.randint(1, 8000) / 100, ws_rng.randint(1, 700) / 100] for _ in range(400)]
  record(ws, "scheduledHoursPerDay", pairs, SALARY / "work_schedule_scheduled_hours_per_day.expected.json.gz", t)
  record(ws, "defaultDayHours", pairs, SALARY / "work_schedule_default_day_hours.expected.json.gz", t)
  salaries: list[object] = [None, 0, 30000, 30000.99, 51158, 33333.33, 12345.675]
  degrees: list[object] = [None, UNDEFINED, 100, 50, 75, 10, 33.33, 0, 12.5]
  record(
    ws,
    "degreeAdjustedMonthlySalary",
    [[m, g] for m in salaries for g in degrees] + [[ws_rng.randint(0, 10_000_000) / 100, ws_rng.randint(1, 10_000) / 100] for _ in range(400)],
    SALARY / "work_schedule_degree_adjusted_monthly_salary.expected.json.gz",
    t,
  )
  vpr = "src/lib/salary/vacation-pay-rate.ts"
  vac_days: list[object] = [25, 29, 30, 31, 0, 35]
  rates: list[object] = [None, UNDEFINED, 0.12, 0.135, 0.144, 0.15, 0.3, 0.1, {"$num": "NaN"}, {"$num": "Infinity"}, "0.2"]
  record(vpr, "resolveVacationPayRate", [[d, r] for d in vac_days for r in rates], SALARY / "vacation_pay_rate_resolve.expected.json.gz", t)
  inputs: list[object] = [
    "",
    "  ",
    "13,5",
    "13.5",
    "12",
    " 14,4 ",
    "abc",
    "1e1",
    "0x10",
    "Infinity",
    "13,5,1",
    "1_0",
    "-2",
    "12.345",
    "12.355",
    None,
    13.5,
    UNDEFINED,
  ]
  record(vpr, "vacationPayRateFromPercentInput", [[v] for v in inputs], SALARY / "vacation_pay_rate_from_percent_input.expected.json.gz", t)
  record(
    vpr,
    "vacationPayRateToPercent",
    [[r] for r in rates] + [[ws_rng.randint(0, 3000) / 10000] for _ in range(200)],
    SALARY / "vacation_pay_rate_to_percent.expected.json.gz",
    t,
  )


if __name__ == "__main__":
  main()
