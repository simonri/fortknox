"""TS-behavior fakes for purchasing's stubs the salary payment-file code reaches (src/lib/bankgiro/*), reports'
salary journal rows and tax's holiday calendar, used only while the stub still raises PortStub (fake_if_stubbed), so
the cases run the real port once the owner lands.

Each fake is the TS function it stands in for, translated line for line. luhnCheckDigit, luhnValidate and
validateBankgiroNumber are tenancy's fakes (api.tests.tenancy.owner_fakes).
"""

import re
from datetime import date, timedelta
from typing import Any

from api.money import js_round2, to_double
from api.tests.tenancy.owner_fakes import luhn_validate

# src/lib/bankgiro/account-number.ts
_MOD11_WEIGHTS = [1, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1]


def _mod11_valid(digits: str) -> bool:
  if len(digits) == 0 or len(digits) > len(_MOD11_WEIGHTS):
    return False
  weights = _MOD11_WEIGHTS[len(_MOD11_WEIGHTS) - len(digits) :]
  total = sum(int(d) * w for d, w in zip(digits, weights, strict=True))
  return total != 0 and total % 11 == 0


def _resolve_clearing_rule(clearing4: int) -> tuple[int, int] | None:
  if clearing4 in (3300, 3782):
    return (2, 1)
  ranges = (
    (1100, 1199, 1, 1),
    (1200, 1399, 1, 1),
    (1400, 2099, 1, 1),
    (2400, 2499, 1, 1),
    (3000, 3299, 1, 1),
    (3410, 3999, 1, 1),
    (5000, 5999, 1, 1),
    (7000, 7999, 1, 1),
    (9400, 9449, 1, 1),
    (4000, 4999, 1, 2),
    (6000, 6999, 2, 2),
    (8000, 8999, 2, 3),
  )
  return next(((t, c) for lo, hi, t, c in ranges if lo <= clearing4 <= hi), None)


def validate_swedish_account_checksum(clearing_raw: str | None, account_raw: str | None) -> str:
  clearing = re.sub(r"[^0-9]", "", clearing_raw or "")
  account = re.sub(r"[^0-9]", "", account_raw or "")
  if len(clearing) < 4 or len(account) == 0:
    return "unknown"
  rule = _resolve_clearing_rule(int(clearing[:4]))
  if rule is None:
    return "unknown"
  rule_type, comment = rule
  if rule_type == 1:
    if len(account) > 7:
      return "unknown"
    full = clearing[:4] + account.rjust(7, "0")
    return "valid" if _mod11_valid(full[-10:] if comment == 1 else full) else "invalid"
  if comment == 1:
    if len(account) > 10:
      return "unknown"
    return "valid" if luhn_validate(account.rjust(10, "0")) else "invalid"
  if comment == 2:
    if len(account) > 9:
      return "unknown"
    return "valid" if _mod11_valid(account.rjust(9, "0")) else "invalid"
  if len(account) < 6 or len(account) > 10:
    return "unknown"
  account_ok = luhn_validate(account)
  clearing_ok = luhn_validate(clearing) if len(clearing) == 5 else True
  return "valid" if account_ok and clearing_ok else "invalid"


# src/lib/reports/salary-journal.ts (reports): toSalaryJournalRow and salaryJournalTotals, on the TS's doubles.
def to_salary_journal_row(sre: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
  emp = sre.get("employee")

  def n(key: str) -> Any:
    value = sre.get(key)
    return to_double(value) if value is not None and not isinstance(value, bool) else value

  return {
    "employeeId": sre.get("employee_id"),
    "employeeName": f"{emp['first_name']} {emp['last_name']}" if emp else "Okänd",
    "personnummerLast4": (emp or {}).get("personnummer_last4") or "????",
    "employmentType": (emp or {}).get("employment_type") or "employee",
    "periodYear": run["period_year"],
    "periodMonth": run["period_month"],
    "paymentDate": run["payment_date"],
    "grossSalary": n("gross_salary"),
    "taxWithheld": n("tax_withheld"),
    "netSalary": n("net_salary"),
    "avgifterAmount": n("avgifter_amount"),
    "avgifterRate": n("avgifter_rate"),
    "vacationAccrual": n("vacation_accrual"),
    "vacationAccrualAvgifter": n("vacation_accrual_avgifter"),
    "totalEmployerCost": n("gross_salary") + n("avgifter_amount") + n("vacation_accrual") + n("vacation_accrual_avgifter"),
    "sickDays": n("sick_days"),
    "vabDays": n("vab_days"),
    "parentalDays": n("parental_days"),
    "vacationDaysTaken": n("vacation_days_taken"),
    "salaryRunStatus": run["status"],
  }


def salary_journal_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
  def total(key: str) -> float:
    s = 0.0
    for r in rows:
      s += r[key]
    return float(js_round2(s))

  keys = ("grossSalary", "taxWithheld", "netSalary", "avgifterAmount", "vacationAccrual", "vacationAccrualAvgifter", "totalEmployerCost")
  return {k: total(k) for k in keys}


# src/lib/tax/swedish-holidays.ts (tax): calculateEasterSunday, getSwedishHolidays and isSwedishHolidayISO, on
# calendar dates (the TS's local-time Date arithmetic only ever moves whole days).
def _easter_sunday(year: int) -> date:
  a = year % 19
  b = year // 100
  c = year % 100
  d = b // 4
  e = b % 4
  f = (b + 8) // 25
  g = (b - f + 1) // 3
  h = (19 * a + b - d - g + 15) % 30
  i = c // 4
  k = c % 4
  l_ = (32 + 2 * e + 2 * i - h - k) % 7
  m = (a + 11 * h + 22 * l_) // 451
  return date(year, (h + l_ - 7 * m + 114) // 31, ((h + l_ - 7 * m + 114) % 31) + 1)


def _swedish_holidays(year: int) -> list[str]:
  easter = _easter_sunday(year)
  midsommarafton = next(date(year, 6, day) for day in range(19, 26) if date(year, 6, day).isoweekday() == 5)
  alla_helgons = next(d for d in (date(year, 10, 31) + timedelta(days=o) for o in range(7)) if d.isoweekday() == 6)
  days = [
    date(year, 1, 1),
    date(year, 1, 6),
    date(year, 5, 1),
    date(year, 6, 6),
    date(year, 12, 24),
    date(year, 12, 25),
    date(year, 12, 26),
    date(year, 12, 31),
    easter - timedelta(days=2),
    easter - timedelta(days=1),
    easter,
    easter + timedelta(days=1),
    easter + timedelta(days=39),
    easter + timedelta(days=49),
    midsommarafton,
    midsommarafton + timedelta(days=1),
    alla_helgons,
  ]
  return [d.isoformat() for d in days]


def is_swedish_holiday_iso(iso_date: str) -> bool:
  if not iso_date[0:4].isdigit():
    return False
  return iso_date in _swedish_holidays(int(iso_date[0:4]))
