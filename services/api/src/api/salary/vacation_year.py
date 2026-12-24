"""Vacation year (semesterår) boundary helpers (port of src/lib/salary/vacation-year.ts, ported early by
salary.api.01).

Two bases (company_settings.salary_vacation_year_basis): 'statutory_apr_mar' (Semesterlagen 3 §, Apr 1 - Mar 31), the
column default a new company starts on, and 'calendar' (sammanfallande intjänande- och semesterår, Jan 1 - Dec 31),
which rests on a kollektivavtal. A row saved before that default keeps the basis it stores, and payroll reads a company
without a settings row as calendar.

vacationBasisAgreementPrompt, what the settings page says about the agreement, is only in the web copy.
"""

from datetime import date, timedelta
from typing import Any, Literal

type VacationYearBasis = Literal["calendar", "statutory_apr_mar"]


def vacation_year_basis_needs_agreement(basis: str) -> bool:
  """Whether a basis needs a kollektivavtal behind it: only one concluded or approved by a central employee organisation
  may move the semesterår from Semesterlagen 3 §'s 1 April to 31 March (2 a § andra stycket)."""
  return basis != "statutory_apr_mar"


def vacation_year_agreement_warnings(requested: str | None) -> list[dict[str, str]]:
  """The warning a settings save over the API or MCP carries when it sets a basis that needs a kollektivavtal: those
  doors have no confirmation to ask, so the answer says it instead."""
  if requested is None or not vacation_year_basis_needs_agreement(requested):
    return []
  return [
    {
      "code": "VACATION_YEAR_NEEDS_COLLECTIVE_AGREEMENT",
      "message_sv": "Ett annat semesterår än 1 april till 31 mars kräver ett kollektivavtal som tillåter det (semesterlagen 2 a §). "
      + "Utan kollektivavtal gäller semesterlagens semesterår, 1 april till 31 mars (3 §).",
      "message_en": "A vacation year other than 1 April to 31 March needs a collective agreement that allows it (semesterlagen 2 a §). "
      + "Without one, the Annual Leave Act's vacation year applies: 1 April to 31 March (3 §).",
    }
  ]


def get_vacation_year_start(date_iso: str, basis: str) -> str:
  """The vacation-year start date (YYYY-MM-DD) containing `date_iso`."""
  year = int(date_iso[0:4])
  month = int(date_iso[5:7])
  if basis == "calendar":
    return f"{year}-01-01"
  # Statutory Apr-Mar: Jan-Mar belongs to the year that started the previous April.
  return f"{year}-04-01" if month >= 4 else f"{year - 1}-04-01"


def get_vacation_year_bounds(year_start_iso: str) -> dict[str, str]:
  """Inclusive start and exclusive end of the vacation year starting at `year_start_iso`."""
  year = int(year_start_iso[0:4])
  month = year_start_iso[5:7]
  return {"start": year_start_iso, "end": f"{year + 1}-{month}-01"}


def get_closable_year_start(as_of_iso: str, basis: str) -> str:
  """The vacation year that ended most recently as of `as_of_iso` (the one a year-close targets)."""
  current = get_vacation_year_start(as_of_iso, basis)
  return f"{int(current[0:4]) - 1}-{current[5:7]}-01"


def get_current_vacation_year(as_of_iso: str, basis: str) -> dict[str, str]:
  """The vacation year containing `as_of_iso`, as its inclusive first and last day."""
  bounds = get_vacation_year_bounds(get_vacation_year_start(as_of_iso, basis))
  end = bounds["end"]
  last_day = date(int(end[0:4]), int(end[5:7]), 1) - timedelta(days=1)
  return {"start": bounds["start"], "end": last_day.isoformat()}


def vacation_basis_control(answer: dict[str, Any] | None, failed: bool) -> dict[str, str]:
  """How the semesterår control renders; fails closed."""
  if failed:
    return {"state": "locked", "reason": "check_failed"}
  if not answer:
    return {"state": "checking"}
  if answer.get("changeable"):
    return {"state": "choice"}
  return {"state": "locked", "reason": "open_balances" if answer.get("reason") == "SETTINGS_VACATION_BASIS_OPEN_BALANCES" else "check_failed"}
