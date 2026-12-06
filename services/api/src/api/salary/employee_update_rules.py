"""The merged-state rules for an employee UPDATE, one copy for every door that updates employees (port of
src/lib/salary/employee-update-rules.ts, ported early by salary.api.01).

A PATCH is sparse (#3008): an absent key leaves the column unchanged and an explicit null clears it. An invariant
spanning a cleared field and a stored one is checked here on `existing` plus `patch`. Jämkning is checked only when
the patch names a jämkning key (#2058), bank details only when the patch changes one of them.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.salary.jamkning_rules import touches_jamkning, validate_jamkning
from api.salary.payment.bank_account import validate_employee_bank_account


@dataclass(frozen=True, slots=True)
class EmployeeUpdateIssue:
  field: str
  message: str


MONTHLY_SALARY_REQUIRED = "Månadslön krävs och måste vara större än 0 för månadslöneform"
HOURLY_RATE_REQUIRED = "Timlön krävs och måste vara större än 0 för timlöneform"
TAX_TABLE_REQUIRED = "Skattetabell krävs för A-skatt anställda"
VAXA_START_REQUIRED = "Startdatum för Växa-stöd måste anges när Växa-stöd är aktiverat"

# The vacation-days rule of the f55bc8614 pin, ported early by platform.delta.03 for lib/api/schemas.ts
# (stubs/platform.csv); validate_employee_update gains it with salary's delta of this file.
VACATION_DAYS_MINIMUM = (
  "Semesterdagar per år måste vara minst 25 (semesterlagen 4 §). Färre dagar går bara med semesterregeln "
  + '"Ingen semester" (none), t.ex. för en företagsledare som inte omfattas av semesterlagen'
)
STATUTORY_VACATION_DAYS = 25


def vacation_days_below_minimum(rule: Any, days: Any) -> bool:
  """Fewer than the statutory 25 days, on any vacation rule but 'none'."""
  return rule != "none" and isinstance(days, int | float) and not isinstance(days, bool) and days < STATUTORY_VACATION_DAYS


# The TS's `undefined` (an absent key) where a caller hands a dict with explicit placeholders.
_ABSENT = object()


def validate_employee_update(existing: Mapping[str, Any], patch: Mapping[str, Any]) -> list[EmployeeUpdateIssue]:
  """Every issue with the row an update would store, in a stable order (salary, tax table, Växa-stöd, jämkning,
  bank). Empty when the update may be written."""
  sent = {key: value for key, value in patch.items() if value is not _ABSENT}
  merged = {**existing, **sent}
  issues: list[EmployeeUpdateIssue] = []

  if merged.get("salary_type") == "monthly" and not _is_positive(merged.get("monthly_salary")):
    issues.append(EmployeeUpdateIssue("monthly_salary", MONTHLY_SALARY_REQUIRED))
  if merged.get("salary_type") == "hourly" and not _is_positive(merged.get("hourly_rate")):
    issues.append(EmployeeUpdateIssue("hourly_rate", HOURLY_RATE_REQUIRED))
  if merged.get("f_skatt_status") == "a_skatt" and not merged.get("is_sidoinkomst") and not merged.get("tax_table_number"):
    issues.append(EmployeeUpdateIssue("tax_table_number", TAX_TABLE_REQUIRED))
  if merged.get("vaxa_stod_eligible") and not merged.get("vaxa_stod_start"):
    issues.append(EmployeeUpdateIssue("vaxa_stod_start", VAXA_START_REQUIRED))

  if touches_jamkning(sent):
    issues.extend(EmployeeUpdateIssue(issue.field, issue.message) for issue in validate_jamkning(merged))

  if _changes(existing, sent, "clearing_number") or _changes(existing, sent, "bank_account_number"):
    for bank_issue in validate_employee_bank_account(merged.get("clearing_number"), merged.get("bank_account_number")):
      issues.append(EmployeeUpdateIssue(bank_issue.field, bank_issue.message))

  return issues


def _is_positive(value: Any) -> bool:
  """A missing (null, cleared), zero or negative salary amount fails."""
  return bool(value) and isinstance(value, int | float | Decimal) and not isinstance(value, bool) and value > 0


def _changes(existing: Mapping[str, Any], sent: Mapping[str, Any], key: str) -> bool:
  return key in sent and sent[key] != existing.get(key)
