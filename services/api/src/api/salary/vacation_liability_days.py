"""Which vacation days the semesterlöneskuld covers on a date, and at which avgifter rate (port of
src/lib/salary/vacation-liability-days.ts, ported early by salary.delta.11). Pure: the semesterårsavslut
(semesterberedning), the Semesterskuld report and the remeasurement (vacation_liability_valuation) value the same days,
so a remeasured company's year close finds next to nothing to adjust.

The liability is the semesterlön still owed for days earned and not taken (K2 punkt 17.10, per employee), after
Semesterlagen (1977:480) 3 § (the intjänandeår), 7 § (paid days earned in proportion to the days employed, rounded up)
and 18 § (sparade dagar stay owed until taken).

- Statutory basis (April to March): on a date inside semesterår Y the employee holds the paid days of Y not yet taken
  (earned the year before), the sparade dagar, and the days being earned in the running intjänandeår (also Y), paid
  during the next semesterår. Those accrue in proportion to the days employed so far; on the year's last day they are
  the next year's entitlement, rounded up.
- Calendar basis (sammanfallande semesterår): the year's paid days are earned through that same year. The owed days are
  earned minus taken, never below zero per employee: a förskott is reclaimable only in the cases Semesterlagen 29 a §
  lists, so it is no asset against the others' liability. On the last day earned is the whole entitlement.

Paid days of an earlier vacation year not closed yet still count: only the close turns them into sparade dagar or lets
them lapse. Days the close moved to forced payout are not counted: they are settled through a salary run.
"""

from datetime import date
from typing import NotRequired, TypedDict

from api.common.dates import add_days_iso
from api.salary.avgift_tier import avgift_age_tier
from api.salary.personnummer import decrypt_personnummer
from api.salary.vacation_ledger import compute_entitled_days
from api.salary.vacation_net_days import round_paid_days
from api.salary.vacation_year import get_vacation_year_bounds

STANDARD_AVGIFTER_RATE = 0.3142
# Ålderspensionsavgift only, for the reduced age tier (SAL 2 kap).
REDUCED_AVGIFTER_RATE = 0.1021


class VacationLiabilityDays(TypedDict):
  """current_year_days: owed days of the vacation year containing the date. current_year_earned_days: that year's paid
  days earned by the date before the days taken (the whole entitlement on the statutory basis, the earned share under
  the calendar basis); absent on rows frozen before it was recorded. earning_days: statutory basis only, days earned so
  far toward the next semesterår."""

  current_year_days: float
  current_year_earned_days: NotRequired[float]
  saved_days: float
  earning_days: float
  unclosed_year_days: float
  total_days: float


def _days_between(from_: str, to: str) -> int:
  return (date.fromisoformat(to) - date.fromisoformat(from_)).days


def _employed_days(start: str, end_exclusive: str, employment_start: str, employment_end: str | None, as_of_date: str) -> tuple[int, int]:
  """Employed days of [start, end_exclusive) that have passed by `as_of_date`, and those of the whole span."""
  from_ = max(employment_start, start)
  until = min(add_days_iso(employment_end, 1), end_exclusive) if employment_end else end_exclusive
  elapsed_end = min(add_days_iso(as_of_date, 1), until)
  return max(0, _days_between(from_, elapsed_end)), max(0, _days_between(from_, until))


def vacation_liability_days(
  *,
  basis: str,
  year_start: str,
  as_of_date: str,
  entitled_days: float,
  taken_days: float,
  saved_days: float,
  vacation_days_per_year: float,
  employment_start: str,
  employment_end: str | None,
  unclosed_year_days: float = 0,
) -> VacationLiabilityDays:
  """`year_start` is the first day of the vacation year containing `as_of_date`; entitled and taken are that year's
  ledger figures in paid days, saved the sparade dagar still held summed over origin years, unclosed the paid days left
  of earlier vacation years not closed yet."""
  bounds = get_vacation_year_bounds(year_start)
  year_is_over = as_of_date >= add_days_iso(bounds["end"], -1)
  elapsed, total = _employed_days(bounds["start"], bounds["end"], employment_start, employment_end, as_of_date)
  earning_days: float = 0
  if basis == "statutory_apr_mar":
    current_year_earned = entitled_days
    if year_is_over:
      # The intjänandeår is over: next year's entitlement, rounded up (7 §).
      earning_days = compute_entitled_days("statutory_apr_mar", bounds["end"], vacation_days_per_year, employment_start)
    else:
      earning_days = min(vacation_days_per_year, (elapsed / _days_between(bounds["start"], bounds["end"])) * vacation_days_per_year)
  else:
    share: float = 1 if year_is_over else min(1, elapsed / total) if total > 0 else 0
    current_year_earned = entitled_days * share

  current = round_paid_days(max(0, current_year_earned - taken_days))
  earning = round_paid_days(earning_days)
  saved = round_paid_days(max(0, saved_days))
  unclosed = round_paid_days(max(0, unclosed_year_days))
  return {
    "current_year_days": current,
    "current_year_earned_days": round_paid_days(max(0, current_year_earned)),
    "saved_days": saved,
    "earning_days": earning,
    "unclosed_year_days": unclosed,
    "total_days": round_paid_days(current + saved + earning + unclosed),
  }


def liability_settlement_year(as_of_date: str) -> int:
  """The year whose avgifter rates the liability on `as_of_date` is provisioned at: the calendar year of the day after.
  The liability is paid out from the next day on, and K2 punkt 17.10 (BFNAR 2025:2) asks for the payout year's rates
  when known. At a vacation year's end this is the year the closing balance settles in."""
  return int(add_days_iso(as_of_date, 1)[0:4])


def liability_avgifter_rate(encrypted_personnummer: str | None, settlement_year: int) -> float:
  """Age-tier avgifter rate for one employee's semesterlöneskuld: born 1937 or earlier none, fyllt 67 vid årets ingång
  (66 before payment year 2026) the ålderspensionsavgift only, otherwise the full rate. The per-run accruals credit 2940
  at the same tiers (calculation-engine step 10), so a flat 31,42 % target would "correct" a right balance for 67+
  staff. The temporary youth discount is not provisioned: it depends on the payment month and a cap and ends September
  2027, so the full rate is the prudent target (ÅRL försiktighetsprincipen). An absent or undecryptable personnummer
  reads the full rate, as the run engine does."""
  if not encrypted_personnummer:
    return STANDARD_AVGIFTER_RATE
  try:
    pnr = decrypt_personnummer(encrypted_personnummer)
  except Exception:
    return STANDARD_AVGIFTER_RATE
  match avgift_age_tier(pnr, settlement_year, 67 if settlement_year >= 2026 else 66):
    case "exempt":
      return 0
    case "reduced":
      return REDUCED_AVGIFTER_RATE
    case _:
      return STANDARD_AVGIFTER_RATE
