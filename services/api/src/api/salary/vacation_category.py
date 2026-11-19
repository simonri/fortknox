"""Vacation pools on a payslip line (port of src/lib/salary/vacation-category.ts; validateVacationCategoryLine and its
constants ported early by salary.api.01, the pool arithmetic stays with salary.api.10)."""

import re
from typing import Any

VACATION_CATEGORIES = ("paid", "extra_paid", "saved", "unpaid", "advance")

VACATION_CATEGORY_VALIDATION_MESSAGE = "Semesterkategori kan bara anges på en semesterrad (item_type vacation)"
VACATION_SAVED_YEAR_VALIDATION_MESSAGE = (
  "Sparår (vacation_saved_year) kan bara anges tillsammans med kategorin saved och måste vara ett fyrsiffrigt år"
)

_YEAR = re.compile(r"[0-9]{4}")


def validate_vacation_category_line(line: dict[str, Any]) -> str | None:
  category = line.get("vacation_category")
  saved_year = line.get("vacation_saved_year")
  if category is not None:
    if line.get("item_type") != "vacation":
      return VACATION_CATEGORY_VALIDATION_MESSAGE
    if category not in VACATION_CATEGORIES:
      return VACATION_CATEGORY_VALIDATION_MESSAGE
  if saved_year is not None:
    if category != "saved":
      return VACATION_SAVED_YEAR_VALIDATION_MESSAGE
    if not _YEAR.fullmatch(saved_year):
      return VACATION_SAVED_YEAR_VALIDATION_MESSAGE
  return None
