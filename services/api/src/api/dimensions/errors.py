"""DimensionValidationError and MandatoryDimensionMissingError (port of src/lib/bookkeeping/dimension-errors.ts).

The typed rejections of validate_entry_dimensions (api.dimensions.resolver) and assert_mandatory_dimensions
(api.dimensions.rules). Dependency-free, as in the TS: the request schemas reach api.dimensions.service while they
load, and api.common.errors / api.common.error_messages check isinstance against these classes and read the public
fields (`issues`, `violations`) as instance attributes named as in the TS, with `code` per class.

The messages are user-facing Swedish (the stays-Swedish bookkeeping surface) and name every offending code so a user
or agent can self-correct in one pass.
"""

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Literal, NotRequired, TypedDict

from api.common.js_error import js_join, js_str
from api.common.zod import UNDEFINED

DIMENSION_VALIDATION_FAILED = "DIMENSION_VALIDATION_FAILED"

type DimensionValidationReason = Literal["unknown_dimension", "unknown_value", "archived_value", "archived_dimension"]
"""unknown_dimension: the SIE dimension number has no registry row. unknown_value: the dimension exists but the code
has no dimension_values row. archived_value: the value exists but is archived (is_active = false).
archived_dimension: the dimension itself is archived: no code under it is usable."""


class DimensionValidationIssue(TypedDict):
  sie_dim_no: str
  """SIE dimension number as keyed in the line bag, e.g. '1' or '6'."""
  code: str | None
  """Offending object code; None when the dimension number itself is unknown."""
  reason: DimensionValidationReason
  dimension_name: NotRequired[str]
  """Registry display name of the dimension, e.g. 'Projekt'. Absent when the dimension has no registry row."""


def _field(record: Mapping[str, Any], key: str) -> str:
  """`${record.key}` in a template literal (undefined when absent, null as 'null')."""
  return js_str(record.get(key, UNDEFINED))


def _dimension_label(issue: Mapping[str, Any]) -> str:
  """How a message names the dimension: the registry name when known, else its SIE number. Never
  "kostnadsställe/projekt": a custom dimension (20 and up) is neither."""
  name = issue.get("dimension_name")
  return f"{js_str(name)} (dimension {_field(issue, 'sie_dim_no')})" if name else f"dimension {_field(issue, 'sie_dim_no')}"


def format_dimension_validation_issue(issue: Mapping[str, Any]) -> str | None:
  """The Swedish user-facing sentence for one validation issue (None, the TS's undefined, for a reason outside the
  union: the exhaustive switch falls off the end, and a join prints it as nothing)."""
  reason = issue.get("reason")
  if reason == "unknown_dimension":
    return f"Okänd dimension {_field(issue, 'sie_dim_no')}. Skapa dimensionen i registret först."
  if reason == "archived_value":
    return f'"{_field(issue, "code")}" i {_dimension_label(issue)} är arkiverat: återaktivera värdet för att använda det.'
  if reason == "unknown_value":
    return f'Okänt värde "{_field(issue, "code")}" i {_dimension_label(issue)}. Skapa värdet i registret först.'
  if reason == "archived_dimension":
    return f'"{_field(issue, "code")}" i {_dimension_label(issue)}: dimensionen är arkiverad. Återaktivera dimensionen för att använda värdet.'
  return None


def _is_dimension_validation_issue(value: Any) -> bool:
  if not isinstance(value, Mapping):
    return False
  if not isinstance(value.get("sie_dim_no"), str):
    return False
  if "dimension_name" in value and not isinstance(value["dimension_name"], str):
    return False
  reason = value.get("reason")
  if reason == "unknown_dimension":
    return True
  return reason in ("unknown_value", "archived_value", "archived_dimension") and isinstance(value.get("code"), str)


def format_dimension_validation_issues(raw: Any) -> str | None:
  """The Swedish message for an untyped issues list (e.g. `details.issues` of a serialized API error envelope), or
  None unless `raw` is a non-empty list holding at least one well-formed issue: callers fall back to their generic
  message. get-error-message reads it so the toast rebuilds the exact per-code sentences."""
  if not isinstance(raw, list | tuple) or len(raw) == 0:
    return None
  issues = [issue for issue in raw if _is_dimension_validation_issue(issue)]
  if not issues:
    return None
  return js_join([format_dimension_validation_issue(issue) for issue in issues], " ")


class DimensionValidationError(Exception):
  """DIMENSION_VALIDATION_FAILED: raised by validate_entry_dimensions when a company with
  company_settings.dimensions_enabled tags a line with a dimension number that has no registry row, a code with no
  dimension_values row, an archived value, or any code of an archived dimension (`issues`). Companies without the
  toggle keep free-text passthrough, and untagged entries never reach the validation."""

  code = DIMENSION_VALIDATION_FAILED
  FIELDS: ClassVar[tuple[str, ...]] = ("issues",)

  def __init__(self, issues: Sequence[DimensionValidationIssue]) -> None:
    self.issues = list(issues)
    self.name = "DimensionValidationError"
    super().__init__(js_join([format_dimension_validation_issue(issue) for issue in self.issues], " "))

  @property
  def message(self) -> str:
    return str(self)


MANDATORY_DIMENSION_MISSING = "MANDATORY_DIMENSION_MISSING"


class MandatoryDimensionViolation(TypedDict):
  account_number: str
  sie_dim_no: str
  """SIE dimension number the rule requires, e.g. '6'."""
  dimension_name: str
  """Registry display name for the dimension, e.g. 'Projekt'."""


def format_mandatory_dimension_violation(violation: Mapping[str, Any]) -> str:
  """The Swedish user-facing sentence for one missing-dimension violation."""
  return f"Konto {_field(violation, 'account_number')} kräver {_field(violation, 'dimension_name')}: välj ett värde innan bokföring."


class MandatoryDimensionMissingError(Exception):
  """MANDATORY_DIMENSION_MISSING: raised at COMMIT time (commit_entry / the bulk-book pre-check) when an active
  'required' account_dimension_rules rule is unsatisfied by a line's bag (`violations`: [{account_number,
  sie_dim_no, dimension_name}]). Drafts may be incomplete by design: the rule bites when the verifikat is about to
  become immutable."""

  code = MANDATORY_DIMENSION_MISSING
  FIELDS: ClassVar[tuple[str, ...]] = ("violations",)

  def __init__(self, violations: Sequence[MandatoryDimensionViolation]) -> None:
    self.violations = list(violations)
    self.name = "MandatoryDimensionMissingError"
    super().__init__(" ".join(format_mandatory_dimension_violation(v) for v in self.violations))

  @property
  def message(self) -> str:
    return str(self)
