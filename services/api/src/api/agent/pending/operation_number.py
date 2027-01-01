"""A proposal's number (port of src/lib/pending-operations/operation-number.ts): pending_operations.operation_number, counting up per
company in creation order, assigned by the database when the proposal is staged and never changed, so a person and an agent can name the
same proposal ("Förslag 128"). Rows are still found by id. A proposal decided before numbers existed has none."""

from collections.abc import Mapping
from typing import Any


def operation_number_of(row: Mapping[str, Any] | None) -> int | None:
  value = row.get("operation_number") if row else None
  if isinstance(value, bool) or not isinstance(value, int | float) or not float(value).is_integer() or value <= 0:
    return None
  return int(value)


def operation_number_field(row: Mapping[str, Any] | None) -> dict[str, int]:
  """operationNumberField: the field of an answer for a payload to spread, `{}` without a number."""
  number = operation_number_of(row)
  return {} if number is None else {"operation_number": number}
