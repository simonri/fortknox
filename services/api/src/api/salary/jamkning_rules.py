"""The one validator for a jämkningsbeslut on an employee row (port of src/lib/salary/jamkning-rules.ts, ported early
by salary.api.01). The database declares the same rule as the CHECK constraint employees_jamkning_dates_check (#2256).
Setting the percentage to null clears the beslut; the dates are then free.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.js_error import database_error_fields, prop
from api.common.zod import OMIT

JAMKNING_FIELDS = ("jamkning_percentage", "jamkning_valid_from", "jamkning_valid_to")

JAMKNING_START_REQUIRED = "Jämkningens startdatum måste anges när jämkningsprocent sätts"
JAMKNING_END_REQUIRED = "Jämkningens slutdatum måste anges när jämkningsprocent sätts"
JAMKNING_ORDER = "Jämkningens slutdatum måste vara efter startdatumet"

JAMKNING_CHECK_CONSTRAINT = "employees_jamkning_dates_check"

JAMKNING_ROW_INCOMPLETE = (
  "Jämkningen måste ha både startdatum och slutdatum, och slutdatumet får inte ligga före startdatumet. "
  "Ladda om uppgifterna och försök igen"
)


@dataclass(frozen=True, slots=True)
class JamkningIssue:
  field: Literal["jamkning_valid_from", "jamkning_valid_to"]
  message: str


def _field(fields: Any, key: str) -> Any:
  """A row dict's key, or a request model's attribute (the request schemas validate themselves)."""
  if isinstance(fields, Mapping):
    return fields.get(key)
  value = getattr(fields, key, None)
  return None if value is OMIT else value


def validate_jamkning(fields: Mapping[str, Any] | Any) -> list[JamkningIssue]:
  """Every issue of the MERGED jämkning state of a row, in field order."""
  issues: list[JamkningIssue] = []
  percentage = _field(fields, "jamkning_percentage")
  from_ = _field(fields, "jamkning_valid_from")
  to = _field(fields, "jamkning_valid_to")
  has_beslut = percentage is not None

  if has_beslut and not from_:
    issues.append(JamkningIssue("jamkning_valid_from", JAMKNING_START_REQUIRED))
  if has_beslut and not to:
    issues.append(JamkningIssue("jamkning_valid_to", JAMKNING_END_REQUIRED))
  if from_ and to and str(to) < str(from_):
    issues.append(JamkningIssue("jamkning_valid_to", JAMKNING_ORDER))
  return issues


def touches_jamkning(patch: Mapping[str, Any]) -> bool:
  """True when a sparse patch names any jämkning key (an explicit null counts)."""
  return any(key in patch for key in JAMKNING_FIELDS)


def jamkning_issue_from_db_error(error: Any, merged: Mapping[str, Any] | None = None) -> JamkningIssue | None:
  """The issue behind a rejection by employees_jamkning_dates_check (SQLSTATE 23514 naming the constraint), or None
  for any other error. The sentence comes from the row the caller meant to store; the umbrella sentence when that row
  passes the validator (a concurrent change)."""
  if error is None:
    return None
  fields = database_error_fields(error)
  if fields is not None:
    code, message = fields["code"], fields["message"]
    orig = getattr(error, "orig", None)
    constraint = getattr(orig, "constraint_name", None) or getattr(getattr(orig, "__cause__", None), "constraint_name", None)
  else:
    code, message, constraint = prop(error, "code"), prop(error, "message"), prop(error, "constraint")
  if code != "23514":
    return None
  named = constraint == JAMKNING_CHECK_CONSTRAINT or (isinstance(message, str) and f'"{JAMKNING_CHECK_CONSTRAINT}"' in message)
  if not named:
    return None
  issues = validate_jamkning(merged or {})
  return issues[0] if issues else JamkningIssue("jamkning_valid_to", JAMKNING_ROW_INCOMPLETE)
