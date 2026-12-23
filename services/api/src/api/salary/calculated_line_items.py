"""Which payslip lines the calculation owns (port of src/lib/salary/calculated-line-items.ts, ported early by
salary.api.01, at f55bc8614 since salary.delta.05). Derived absence and premium lines, benefit- and recurring-line
derivations, the automatic semesterersättning, the vacation rows priced from vacation days and the öresavrundning are rewritten by every recalculation, so the manual line doors refuse them."""

from typing import Any

VACATION_COMPENSATION_SOURCE = "vacation_compensation"

# Provenance of the rows derived from vacation days taken (semestertillägg, semesterlön, semesterlöneavdrag, obetalda
# dagar). Always on item_type 'vacation', with no quantity: the days are on the operator's own vacation line, which the
# vacation ledger counts.
VACATION_PAY_SOURCE = "vacation_pay"

DERIVED_ABSENCE_TYPES = ("sick_karens", "sick_day2_14", "sick_day15_plus", "vab", "parental_leave", "unpaid_leave")
DERIVED_PREMIUM_TYPES = ("overtime_50", "overtime_100", "ob_weekday_evening", "ob_weekend", "ob_night", "ob_holiday")


def is_automatic_vacation_line(line: dict[str, Any]) -> bool:
  return line.get("item_type") == "semesterersattning" and line.get("calculation_source") == VACATION_COMPENSATION_SOURCE


def is_derived_vacation_pay_line(line: dict[str, Any]) -> bool:
  return line.get("item_type") == "vacation" and line.get("calculation_source") == VACATION_PAY_SOURCE


def is_calculated_line_type(item_type: Any) -> bool:
  return item_type in DERIVED_ABSENCE_TYPES or item_type in DERIVED_PREMIUM_TYPES


def is_calculated_line(line: dict[str, Any]) -> bool:
  return (
    is_calculated_line_type(line.get("item_type"))
    or bool(line.get("source_benefit_id"))
    or bool(line.get("source_recurring_line_id"))
    or is_automatic_vacation_line(line)
    or is_derived_vacation_pay_line(line)
    or line.get("item_type") == "oresavrundning"
  )
