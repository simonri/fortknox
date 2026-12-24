"""The merged-state rules for an employee UPDATE, one copy for every door that updates employees (port of
src/lib/salary/employee-update-rules.ts, ported early by salary.api.01).

A PATCH is sparse (#3008): an absent key leaves the column unchanged and an explicit null clears it. An invariant
spanning a cleared field and a stored one is checked here on `existing` plus `patch`. Gating per rule: salary amount,
tax table and Växa-stöd start always; vacation days, jämkning (#2058), förhöjt skatteavdrag and the Fora code only when
the patch names one of their keys; bank details only when the patch changes one of them; sammalöneregeln only when the
patch changes employment_degree (semesterlagen 16 § andra stycket 3-4). The EF-owner rule is not here: it needs the
company's entity type.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.money import to_double
from api.salary.extra_tax import touches_extra_tax, validate_extra_tax
from api.salary.fora_markup import touches_fora_markup, validate_fora_markup
from api.salary.jamkning_rules import touches_jamkning, validate_jamkning
from api.salary.payment.bank_account import validate_employee_bank_account


@dataclass(frozen=True, slots=True)
class EmployeeUpdateIssue:
  field: str
  message: str
  # A registered error code when the issue has its own; None means VALIDATION_ERROR.
  code: str | None = None


MONTHLY_SALARY_REQUIRED = "Månadslön krävs och måste vara större än 0 för månadslöneform"
HOURLY_RATE_REQUIRED = "Timlön krävs och måste vara större än 0 för timlöneform"
TAX_TABLE_REQUIRED = "Skattetabell krävs för A-skatt anställda"
VAXA_START_REQUIRED = "Startdatum för Växa-stöd måste anges när Växa-stöd är aktiverat"

VACATION_DAYS_MINIMUM = (
  "Semesterdagar per år måste vara minst 25 (semesterlagen 4 §). Färre dagar går bara med semesterregeln "
  + '"Ingen semester" (none), t.ex. för en företagsledare som inte omfattas av semesterlagen'
)
STATUTORY_VACATION_DAYS = 25


def vacation_days_below_minimum(rule: Any, days: Any) -> bool:
  """Fewer than the statutory 25 days, on any vacation rule but 'none'."""
  return rule != "none" and isinstance(days, int | float) and not isinstance(days, bool) and days < STATUTORY_VACATION_DAYS


# Semesterlagen 16 § andra stycket 3 and 4: holiday pay is calculated under procentregeln for an employee whose
# sysselsättningsgrad varied during the intjänandeår or changed before the semestertillfälle. So a changed
# employment_degree on a sammalöneregeln employee needs, in the same update, a switch away from sammalöneregeln or the
# confirmation that a central kollektivavtal deviates (2 a § andra stycket), which the command records in audit_log.
EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED = "EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED"
SAMMALONEREGELN_DEGREE_CHANGED = (
  "Sysselsättningsgraden ändras för en anställd med sammalöneregeln. Enligt semesterlagen 16 § andra stycket 3-4 beräknas "
  + "semesterlönen då enligt procentregeln: byt semesterregel till procentregeln i samma ändring, eller bekräfta att ett "
  + "centralt kollektivavtal tillåter sammalöneregeln (semesterlagen 2 a §)"
)

# The update key that carries the kollektivavtal confirmation: a request key only, never an employees column.
SAMMALONEREGELN_KOLLEKTIVAVTAL_KEY = "sammaloneregeln_kollektivavtal_confirmed"
EMPLOYEE_UPDATE_REQUEST_ONLY_KEYS = frozenset({SAMMALONEREGELN_KOLLEKTIVAVTAL_KEY})


def sammaloneregeln_degree_change(existing: Mapping[str, Any], patch: Mapping[str, Any]) -> tuple[float, float] | None:
  """The employment degree change (from, to) a sammalöneregeln employee would keep after this update, or None: the
  degree is not sent, is sent unchanged (the dashboard form always sends it), or the row leaves sammalöneregeln."""
  sent = patch.get("employment_degree")
  if sent is None:
    return None
  stored = existing.get("employment_degree")
  from_, to = to_double(100 if stored is None else stored), to_double(sent)
  if from_ == to:
    return None
  rule = patch["vacation_rule"] if "vacation_rule" in patch else existing.get("vacation_rule")
  return (from_, to) if rule == "sammaloneregeln" else None


# The TS's `undefined` (an absent key) where a caller hands a dict with explicit placeholders.
_ABSENT = object()


def validate_employee_update(
  existing: Mapping[str, Any], patch: Mapping[str, Any], *, sammaloneregeln_kollektivavtal: bool = False
) -> list[EmployeeUpdateIssue]:
  """Every issue with the row an update would store, in a stable order (salary, tax table, Växa-stöd, vacation days,
  jämkning, extra tax, bank, Fora code, sammalöneregeln). Empty when the update may be written.
  `sammaloneregeln_kollektivavtal`: the request carried SAMMALONEREGELN_KOLLEKTIVAVTAL_KEY: true."""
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

  # The merged rule: an employee leaving 'none' with 0 days stored is caught without blocking unrelated edits.
  if ("vacation_rule" in sent or "vacation_days_per_year" in sent) and vacation_days_below_minimum(
    merged.get("vacation_rule"), merged.get("vacation_days_per_year")
  ):
    issues.append(EmployeeUpdateIssue("vacation_days_per_year", VACATION_DAYS_MINIMUM))

  if touches_jamkning(sent):
    issues.extend(EmployeeUpdateIssue(issue.field, issue.message) for issue in validate_jamkning(merged))

  if touches_extra_tax(sent):
    issues.extend(EmployeeUpdateIssue(issue.field, issue.message) for issue in validate_extra_tax(merged))

  if _changes(existing, sent, "clearing_number") or _changes(existing, sent, "bank_account_number"):
    for bank_issue in validate_employee_bank_account(merged.get("clearing_number"), merged.get("bank_account_number")):
      issues.append(EmployeeUpdateIssue(bank_issue.field, bank_issue.message))

  if touches_fora_markup(sent):
    issues.extend(EmployeeUpdateIssue(issue.field, issue.message) for issue in validate_fora_markup(merged))

  if sammaloneregeln_degree_change(existing, sent) is not None and not sammaloneregeln_kollektivavtal:
    issues.append(EmployeeUpdateIssue("vacation_rule", SAMMALONEREGELN_DEGREE_CHANGED, EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED))

  return issues


def _is_positive(value: Any) -> bool:
  """A missing (null, cleared), zero or negative salary amount fails."""
  return bool(value) and isinstance(value, int | float | Decimal) and not isinstance(value, bool) and value > 0


def _changes(existing: Mapping[str, Any], sent: Mapping[str, Any], key: str) -> bool:
  return key in sent and sent[key] != existing.get(key)
