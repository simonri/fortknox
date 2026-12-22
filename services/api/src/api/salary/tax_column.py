"""Skattetabell columns (port of src/lib/salary/tax-column.ts).

Columns 1-6 per Skatteverket, numbered as in the imported tax-table data (api.salary.tax_tables_fallback) and the
payroll reference (.claude/skills/swedish-payroll/references/tax-tables.md).
"""

import re
from typing import TypedDict

from api.salary.personnummer import extract_birth_date

_NON_DIGIT = re.compile(r"[^0-9]")


class TaxColumnOption(TypedDict):
  value: int
  label: str
  """Short label for the select option."""
  description: str
  """One-line clarification shown under the select / in the option."""


def tax_column_age_limit(year: int) -> int:
  """The age at årets ingång that separates the columns: 66 through income year 2026, 67 from 2027 (Skatteverket,
  "Skattetabell för beräkning av skatteavdrag för år 2027"; the age limit of the seniors' jobbskatteavdrag was raised)."""
  return 67 if year >= 2027 else 66


def tax_column_options(year: int) -> list[TaxColumnOption]:
  age = tax_column_age_limit(year)
  early_pension: TaxColumnOption = (
    {"value": 6, "label": f"Pension före {age} år", "description": f"Född {year - age} eller senare"}
    if year >= 2027
    else {"value": 6, "label": "Pension före 65 år", "description": "Född 1951 eller senare"}
  )
  return [
    {"value": 1, "label": f"Anställd under {age} år", "description": "Standard: det vanligaste valet"},
    {"value": 2, "label": f"Pensionär {age}+ år", "description": f"Pension till den som fyllt {age} år vid årets ingång"},
    {"value": 3, "label": f"Anställd {age}+ år", "description": "Lön med förhöjt jobbskatteavdrag"},
    {"value": 4, "label": f"Sjuk- eller aktivitetsersättning, under {age} år", "description": "Ersättning från Försäkringskassan"},
    {"value": 5, "label": "Kolumn 5 (särskilda fall)", "description": "Varierar per år enligt SKVFS"},
    early_pension,
  ]


def get_tax_column_option(value: int, year: int) -> TaxColumnOption | None:
  return next((o for o in tax_column_options(year) if o["value"] == value), None)


def derive_tax_column(personnummer: str, year: int) -> int | None:
  """The tax column of a salaried EMPLOYEE from their birth year: 1 for one who has NOT reached the age limit
  by the start of the income year ("född 1960 eller senare" = kolumn 1 for both 2026 and 2027, so birth year, not exact
  date), else None. Past it the column (2 pension vs 3 working senior) depends on the income type, so the UI asks.

  `personnummer` is full (YYYYMMDDNNNN) or masked (YYYYMMDD-XXXX): only the leading 8 birthdate digits are used.
  """
  if len(_NON_DIGIT.sub("", personnummer)) < 8:
    return None

  birth_year = extract_birth_date(personnummer)["year"]
  if not birth_year or birth_year < 1900 or birth_year > year:
    return None

  # "fyllt 66 år vid årets ingång": born in (year - 66) or later has not turned 66 by Jan 1 of `year`.
  return 1 if birth_year >= year - tax_column_age_limit(year) else None
