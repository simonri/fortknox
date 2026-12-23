"""Record the salary.api.06 parity fixtures from Accounted (PLAN §6.2): the payslip as the PDF, the token surface and
the send print it.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_salary_api06.py          # writes the *.expected.json.gz files

Fixtures (under salary/), TS export -> Python:
- build_payslip_data.expected.json.gz: payslips/build-payslip-data.ts#buildPayslipData -> build_payslip_data

The payslip grid covers every audience (employer, employee with each switch pair, null and missing settings), runs
issued with either snapshot or not yet, stored deviation windows equal to and different from the pay month, the
override columns set and unset (zero included), the tax table snapshot against the employee's own table, engångsskatt
percentages, unsorted line items with and without quantity, the växa-stöd refund step, and two-decimal amounts whose
double sums drift (totalEmployerCost and the effective net). The personnummer is a raw 12-digit value, which
decryptPersonnummer passes through on both sides. Base salary, recurring and manual text rows shuffled among the others
pin the payslip order; the requested extra tax and an F-skatt payee pin the effective figures. Seeded, so a re-record reproduces the files.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
SALARY = HERE.parents[3] / "services/api/src/api/tests/parity/salary"
SEED = 20261123

VAXA_STEP = "Växa-stöd: ansök om återbetalning hos Skatteverket"

ITEM_TYPES = [
  "monthly_salary",
  "bonus",
  "benefit_car",
  "benefit_meals",
  "benefit_housing",
  "benefit_other",
  "net_deduction_benefit_payment",
  "gross_deduction_other",
  "gross_deduction_pension",
  "net_deduction_union",
  "sick_deduction",
]


def _money(rng: random.Random, lo: float, hi: float) -> float:
  return round(rng.uniform(lo, hi), 2)


def _maybe_money(rng: random.Random, lo: float, hi: float) -> float | None:
  roll = rng.random()
  if roll < 0.6:
    return None
  if roll < 0.68:
    return 0
  return _money(rng, lo, hi)


def _audience(rng: random.Random) -> dict[str, object]:
  roll = rng.random()
  if roll < 0.35:
    return {"kind": "employer"}
  if roll < 0.45:
    return {"kind": "employee", "settings": None}
  if roll < 0.5:
    return {"kind": "employee"}
  pick = [True, False, None]
  return {
    "kind": "employee",
    "settings": {"salary_payslip_show_employer_cost": rng.choice(pick), "salary_payslip_show_breakdown": rng.choice(pick)},
  }


def _run(rng: random.Random) -> dict[str, object]:
  year = rng.choice([2025, 2026])
  month = rng.randint(1, 12)
  run: dict[str, object] = {"period_year": year, "period_month": month, "payment_date": f"{year}-{month:02d}-25"}
  roll = rng.random()
  if roll < 0.3:
    prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
    last = [31, 29 if prev_year % 4 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][prev_month - 1]
    run["deviation_period_start"] = f"{prev_year}-{prev_month:02d}-01"
    run["deviation_period_end"] = f"{prev_year}-{prev_month:02d}-{last:02d}"
  elif roll < 0.45:
    last = [31, 29 if year % 4 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    run["deviation_period_start"] = f"{year}-{month:02d}-01"
    run["deviation_period_end"] = f"{year}-{month:02d}-{last:02d}"
  elif roll < 0.55:
    run["deviation_period_start"] = None
    run["deviation_period_end"] = None
  issued = rng.random()
  if issued < 0.3:
    run["payslip_sections_issued_at"] = "2026-06-24T08:00:00.000Z"
    run["payslip_show_employer_cost"] = rng.choice([True, False, None])
    run["payslip_show_breakdown"] = rng.choice([True, False, None])
  elif issued < 0.45:
    run["payslip_sections_issued_at"] = None
    run["payslip_show_employer_cost"] = None
    run["payslip_show_breakdown"] = None
  return run


def _line_items(rng: random.Random) -> list[dict[str, object]]:
  items: list[dict[str, object]] = []
  for i in range(rng.choice([0, 1, 1, 2, 3, 5])):
    item: dict[str, object] = {
      "description": rng.choice(["Grundlön", "Bonus", "Förmån", "Sjukavdrag", "Övertid", "Kostförmån"]),
      "amount": _money(rng, -5000, 60000),
      "sort_order": rng.choice([0, 1, 2, 10, 20, None, i]),
    }
    if rng.random() < 0.5:
      item["quantity"] = rng.choice([1, 2, 0.5, 8, 160])
      item["unit_price"] = _money(rng, -2000, 40000)
    kind = rng.random()
    if kind < 0.6:
      item["item_type"] = rng.choice(["monthly_salary", "hourly_salary", "bonus", "text", "text"])
      if item["item_type"] == "text":
        item["source_recurring_line_id"] = rng.choice([None, "r1"])
    roll = rng.random()
    if roll < 0.2:
      item["one_off_tax_percent"] = rng.choice([30, 34, 12.5, 0, 50])
    elif roll < 0.4:
      item["one_off_tax_percent"] = None
    items.append(item)
  return items


def _sre(rng: random.Random) -> dict[str, object]:
  gross = _money(rng, 0, 90000)
  tax = _money(rng, 0, gross * 0.5 + 1)
  steps: list[dict[str, object]] = [{"label": "Bruttolön", "formula": "grundlön + tillägg", "output": gross}]
  if rng.random() < 0.3:
    steps.append({"label": VAXA_STEP, "formula": "växa-stöd sänker inte avgiften", "output": None})
  if rng.random() < 0.4:
    steps.append({"label": "Arbetsgivaravgifter", "formula": "brutto x 31,42 %", "output": _money(rng, 0, 30000)})
  breakdown_roll = rng.random()
  breakdown: object = {"steps": steps} if breakdown_roll < 0.7 else (None if breakdown_roll < 0.85 else {})
  sre: dict[str, object] = {
    "gross_salary": gross,
    "tax_withheld": tax,
    "tax_withheld_override": _maybe_money(rng, 0, 20000),
    "avgifter_rate": rng.choice([0.3142, 0.1021, 0.2081, 0, 0.1949]),
    "avgifter_amount": _money(rng, 0, 30000),
    "avgifter_amount_override": _maybe_money(rng, 0, 30000),
    "avgifter_basis_override": _maybe_money(rng, 0, 90000),
    "override_reason": rng.choice([None, "", "jämkning", "justering"]),
    "net_salary": _money(rng, 0, 70000),
    "vacation_accrual": _money(rng, -2000, 9000),
    "vacation_accrual_avgifter": _money(rng, 0, 3000),
    "ytd_gross": _money(rng, 0, 900000),
    "ytd_tax": _money(rng, 0, 300000),
    "ytd_net": rng.choice([None, _money(rng, 0, 600000)]),
    "calculation_breakdown": breakdown,
    "line_items": _line_items(rng),
  }
  if rng.random() < 0.4:
    sre["extra_tax_withheld"] = rng.choice([None, 0, 500, 1234.5])
  snap = rng.random()
  if snap < 0.4:
    sre["tax_table_number"] = rng.choice([None, 29, 33, 34, 35])
    sre["tax_column"] = rng.choice([None, 1, 2, 3, 6])
    sre["tax_table_year"] = rng.choice([None, 2025, 2026])
  elif snap < 0.6:
    sre["tax_table_number"] = None
    sre["tax_column"] = None
    sre["tax_table_year"] = None
  return sre


def _employee(rng: random.Random) -> dict[str, object]:
  emp: dict[str, object] = {
    "first_name": rng.choice(["Anna", "Bo", "Åsa"]),
    "last_name": rng.choice(["Exempelsson", "Ek", "Öberg"]),
    "personnummer": rng.choice(["199001019802", "198506159802", "200301011234"]),
    "employment_type": rng.choice(["employee", "company_owner", "board_member", "consultant"]),
    "tax_table_number": rng.choice([None, 0, 32, 33, 34]),
    "tax_column": rng.choice([None, 1, 2, 4]),
    "clearing_number": rng.choice([None, "", "8327", "6000"]),
    "bank_account_number": rng.choice([None, "", "9876543", "123", "1234567890"]),
  }
  if rng.random() < 0.5:
    emp["f_skatt_status"] = rng.choice([None, "a_skatt", "f_skatt", "fa_skatt"])
  return emp


def payslip_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  while len(out) < n:
    company = {"name": "Bolaget AB", "org_number": rng.choice([None, "", "5560000000"])}
    out.append([{"run": _run(rng), "sre": _sre(rng), "employee": _employee(rng), "company": company, "audience": _audience(rng)}])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/salary/payslips/build-payslip-data.ts", "buildPayslipData", payslip_cases(rng, 1_000), SALARY / "build_payslip_data.expected.json.gz", t)


if __name__ == "__main__":
  main()
