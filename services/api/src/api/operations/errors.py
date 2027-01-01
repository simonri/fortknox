"""A failed operation outcome as a raised value (port of src/lib/operations/errors.ts), for the doors that report failures by raising
(the MCP tools, the approval of a staged operation). The registry code rides on `code`, which get_structured_error reads first, so an
agent gets the code the v1 envelope carries, and the outcome's own next step on `remediation`, which it reads before the registry's."""

from typing import Any, NoReturn

from api.common.structured_errors import get_error_entry


class OperationError(Exception):
  def __init__(self, code: str, *, details: Any = None, message_sv: str | None = None, remediation: Any = None) -> None:
    entry = get_error_entry(code)
    super().__init__(message_sv if message_sv is not None else entry.message_sv if entry is not None else code)
    self.code = code
    self.details = details
    if remediation:
      self.remediation = remediation


def throw_outcome_failure(outcome: Any) -> NoReturn:
  """throwOutcomeFailure: raise the failure of an outcome; a wrapped error is raised as it is. Any of the services' outcome shapes, of
  which the settings' has no remediation."""
  if outcome.error:
    raise outcome.error
  raise OperationError(outcome.code, details=outcome.details, message_sv=outcome.message_sv, remediation=getattr(outcome, "remediation", None))
