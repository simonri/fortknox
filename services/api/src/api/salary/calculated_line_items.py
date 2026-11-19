"""Which payslip lines the calculation owns (port of src/lib/salary/calculated-line-items.ts, ported early by
salary.api.01). Derived absence and premium lines, benefit- and recurring-line derivations, the automatic
semesterersättning and the öresavrundning are rewritten by every recalculation, so the manual line doors refuse them."""

from typing import Any

VACATION_COMPENSATION_SOURCE = "vacation_compensation"

DERIVED_ABSENCE_TYPES = ("sick_karens", "sick_day2_14", "sick_day15_plus", "vab", "parental_leave", "unpaid_leave")
DERIVED_PREMIUM_TYPES = ("overtime_50", "overtime_100", "ob_weekday_evening", "ob_weekend", "ob_night", "ob_holiday")


def is_automatic_vacation_line(line: dict[str, Any]) -> bool:
  return line.get("item_type") == "semesterersattning" and line.get("calculation_source") == VACATION_COMPENSATION_SOURCE


def is_calculated_line_type(item_type: Any) -> bool:
  return item_type in DERIVED_ABSENCE_TYPES or item_type in DERIVED_PREMIUM_TYPES


def is_calculated_line(line: dict[str, Any]) -> bool:
  return (
    is_calculated_line_type(line.get("item_type"))
    or bool(line.get("source_benefit_id"))
    or bool(line.get("source_recurring_line_id"))
    or is_automatic_vacation_line(line)
    or line.get("item_type") == "oresavrundning"
  )
