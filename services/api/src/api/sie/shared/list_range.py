"""The refusal of a list page past the end, as Accounted's `select(..., { count: 'exact' }).range()` answered it."""

from typing import Any


def range_error(offset: int | None, total: int) -> dict[str, Any] | None:
  """PostgREST's PGRST103 (416) body when the offset lies beyond the counted total; an offset at the total is an empty
  page."""
  if offset is None or offset <= total:
    return None
  return {
    "code": "PGRST103",
    "details": f"An offset of {offset} was requested, but there are only {total} rows.",
    "hint": None,
    "message": "Requested range not satisfiable",
  }
