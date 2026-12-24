"""Record the salary.api.11 fixtures from Accounted (PLAN §6.2): the arbetsgivaravgiftsunderlag of a year, Fora's monthly
file and pay figure, the extra skatteavdrag and the late days' words.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api11.py    # writes the *.expected.json.gz files

Fixtures (under salary/), TS export -> Python:
- avgifter_basis.expected.json.gz: salary_api11_oracle.ts#avgifterBasis (generateAvgifterBasis) -> build_avgifter_basis
- fora_file.expected.json.gz: lib/salary/fora/file.ts#buildForaFile -> fora.file.build_fora_file
- fora_pay_amount.expected.json.gz: lib/salary/fora/pay.ts#foraPayAmount -> fora.pay.fora_pay_amount
- extra_tax.expected.json.gz: lib/salary/extra-tax.ts#computeExtraTax -> extra_tax.compute_extra_tax
- late_days_suffix.expected.json.gz: lib/salary/late-days.ts#lateDaysSuffix -> late_days.late_days_suffix

avgifter_basis: random rosters over several runs: every stored category and rate (legacy null and växa-stöd rows included), öre in the
underlag, overrides, F-skatt payees and borttag, runs of every status, paid in, after and across the period and the year,
calculated with and without regional support, and with the sats missing from the snapshot. fora_file: random staffs with
names in every Swedish letter, long names and addresses, samordningsnummer with whole and broken addresses, codes and
employments starting and ending around the month, half kronor and negative pay. late_days_suffix: random dates over the
Christmas, Easter and midsummer holidays.
"""

import json
import os
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/salary"

RATES = {"avgifterTotal": 0.3142, "avgifterReduced65plus": 0.1021, "avgifterYouthRate": 0.2081, "avgifterYouthSalaryCap": 25000}
PARAMS = [RATES, RATES, {**RATES, "salary_regional_support": True}, {"avgifterTotal": 0.3142}, {**RATES, "avgifterTotal": "0.3142"}, {}, None]
CATEGORIES = [
  ("standard", 0.3142),
  ("standard", 0.3142),
  ("reduced_65plus", 0.1021),
  ("youth", 0.2081),
  ("vaxa_stod", 0.1021),
  ("exempt", 0),
  (None, 0.3142),
  (None, 0.1021),
  (None, 0.2081),
]
PAID = ["2026-01-25", "2026-02-25", "2026-02-27", "2026-12-23", "2027-01-08", "2025-12-29"]


def _run(rng: random.Random, n: int) -> dict[str, object]:
  payment_date = rng.choice(PAID)
  year, month = int(payment_date[:4]), int(payment_date[5:7])
  if rng.random() < 0.3:
    year, month = (year - 1, 12) if month == 1 else (year, month - 1)
  status = rng.choice(["booked", "booked", "booked", "booked", "approved", "corrected"])
  params = rng.choice(PARAMS)
  return {"id": f"run-{n}", "period_year": year, "period_month": month, "payment_date": payment_date, "status": status, "calculation_params": params}


def _row(rng: random.Random, n: int, run: dict[str, object]) -> dict[str, object]:
  category, rate = rng.choice(CATEGORIES)
  basis = rng.choice([0, 25000, 25000.5, 30000, 30000.99, round(rng.uniform(100, 90000), 2)])
  return {
    "id": f"row-{n:04d}",
    "avgifter_basis": basis,
    "avgifter_amount": round(basis * rate, 2),
    "avgifter_rate": rate,
    "avgifter_category": category,
    "avgifter_basis_override": rng.choice([None, None, None, None, 0, 12345.67]),
    "avgifter_amount_override": rng.choice([None, None, None, None, 0, 7855, 16075.9]),
    "removed_from_agi": rng.random() < 0.05,
    "employee": {"f_skatt_status": rng.choice(["a_skatt", "a_skatt", "a_skatt", "a_skatt", "f_skatt", "fa_skatt", "not_verified"])},
    "salary_run": run,
  }


def avgifter_basis() -> list[list[object]]:
  rng = random.Random(1111)
  out: list[list[object]] = [[[], 2026]]
  for _ in range(500):
    runs = [_run(rng, n) for n in range(rng.randint(1, 5))]
    rows = [_row(rng, n, rng.choice(runs)) for n in range(rng.randint(1, 9))]
    out.append([rows, rng.choice([2026, 2026, 2026, 2027, 2025])])
  return out


FIRST_NAMES = ["Kalle", "Åke", "Örjan", "Ärla", "anna", "Anna-Lena", "Ann Britt", " Bo ", "Zoë", "É" * 41, "Mc" * 25]
LAST_NAMES = ["Hall", "hall", "Öberg", "Ek", "Åberg", "Ärlig", "von Essen", "Van Dam", "Wik", "Vik", "O'Neil", "Lång" * 11]
FORA_DATES = ["2023-12-31", "2024-01-01", "2024-01-31", "2024-02-01", "2024-02-15", "2024-02-29", "2024-03-01", "2024-06-01"]
PAY = [None, 0, 30000, 31249.5, 31249.49, 0.5, -0.5, -0.49, -1200, -1200.5, 1.005]


def _fora_employee(rng: random.Random, n: int) -> dict[str, object]:
  return {
    "id": f"emp-{n}",
    "personnummer": rng.choice(["195408012230", "199812172386", "197801862397", "197801912340", "197801922348"]),
    "firstName": rng.choice(FIRST_NAMES),
    "lastName": rng.choice(LAST_NAMES),
    "addressLine1": rng.choice(["Sveavägen 44", "  Storgatan 1 ", "Lång gata " * 8, "Sveavägen 44", " ", None]),
    "postalCode": rng.choice(["111 34", "11134", " 111 34 ", "111\u00a034", "11134", "1113", "SE-11134", None]),
    "city": rng.choice(["Stockholm", " Malmö ", "Ort" * 15, "Stockholm", "", None]),
    "fokId": "FOK306834",
    "fokStartDate": rng.choice(FORA_DATES),
    "employmentStart": rng.choice(["2020-03-01", "2020-03-01", *FORA_DATES]),
    "employmentEnd": rng.choice([None, None, None, *FORA_DATES]),
    "pay": rng.choice([*PAY, round(rng.uniform(-5000, 90000), 2)]),
  }


def fora_file() -> list[list[object]]:
  rng = random.Random(1112)
  out: list[list[object]] = []
  for n in range(600):
    org_number = rng.choice(["", "123", "83556677-8899"]) if n % 20 == 0 else rng.choice(["556560-1712", "5565601712", "16556560-1712"])
    staff = [_fora_employee(rng, i) for i in range(rng.randint(0, 5))]
    out.append([{"orgNumber": org_number, "year": 2024, "month": rng.choice([1, 2, 2, 2, 12]), "employees": staff}])
  return out


def fora_pay_amount() -> list[list[object]]:
  rng = random.Random(1113)
  types = ["traktamente_taxable", "mileage_taxable", "traktamente_taxfree", "monthly_salary", "bonus", "gross_deduction_pension", "text", "unknown"]
  out: list[list[object]] = []
  for _ in range(600):
    lines = [
      {
        "item_type": rng.choice(types),
        "amount": rng.choice([0.1, 480.4, 1.005, round(rng.uniform(-900, 900), 2), str(round(rng.uniform(0, 900), 2))]),
        "is_taxable": rng.choice([True, True, True, False, None]),
        "is_gross_deduction": rng.choice([False, False, False, True, None]),
        "is_net_deduction": rng.choice([False, False, False, True, None]),
      }
      for _ in range(rng.randint(0, 6))
    ]
    gross = round(rng.uniform(0, 90000), 2)
    out.append([rng.choice([gross, str(gross), 0.3]), lines])
  return out


def extra_tax() -> list[list[object]]:
  rng = random.Random(1114)
  out: list[list[object]] = []
  for n in range(800):
    gross = rng.choice([0, 26161.27, 10000.9, round(rng.uniform(0, 90000), 2)])
    form = n % 8
    out.append(
      [
        {
          "amount": rng.choice([1, 500, 9000, 1_000_000]) if form < 3 else None,
          "percentage": rng.choice([15, 30, 45, 100, 12.25, 33.33, round(rng.uniform(0.01, 100), 2)]) if 3 <= form < 7 else None,
          "branch": rng.choice(["table", "table", "table", "jamkning", "jamkning", "f_skatt", "not_verified", "sidoinkomst", "fallback"]),
          "taxableIncome": round(gross + rng.choice([0, 0, 900, 3000.55]), 2),
          "grossSalary": gross,
          "netDeductions": rng.choice([0, 0, 2000, 312.45]),
          "statutoryTax": rng.choice([0, 1500, int(gross * 0.2), int(gross * 0.45)]),
        }
      ]
    )
  return out


def late_days_suffix() -> list[list[object]]:
  rng = random.Random(1115)
  out: list[list[object]] = [[[], True], [[], False]]
  for _ in range(500):
    start = date.fromisoformat(rng.choice(["2025-12-19", "2026-03-30", "2026-04-28", "2026-06-15", "2026-10-26", "2026-12-21"]))
    days = [(start + timedelta(days=rng.randint(0, 16))).isoformat() for _ in range(rng.randint(1, 9))]
    out.append([days, rng.random() < 0.5])
  return out


FIXTURES = [
  ("parity:salary_api11_oracle.ts", "avgifterBasis", "avgifter_basis", avgifter_basis),
  ("src/lib/salary/fora/file.ts", "buildForaFile", "fora_file", fora_file),
  ("src/lib/salary/fora/pay.ts", "foraPayAmount", "fora_pay_amount", fora_pay_amount),
  ("src/lib/salary/extra-tax.ts", "computeExtraTax", "extra_tax", extra_tax),
  ("src/lib/salary/late-days.ts", "lateDaysSuffix", "late_days_suffix", late_days_suffix),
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
