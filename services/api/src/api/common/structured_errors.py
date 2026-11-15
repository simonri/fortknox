"""Canonical registry of structured error codes used by both REST routes and the MCP server
(lib/errors/structured-errors.ts; the data is generated into api.common.error_registry).

Each entry defines the status errorResponse() answers with, the Swedish user-facing message, the English message for
agents and logs, and an optional remediation. Codes follow `<DOMAIN>_<OPERATION>_<CAUSE>` and are stable forever once
shipped: agents pattern-match on them.
"""

from typing import Any

from api.common.error_entry import StructuredErrorEntry, StructuredErrorRemediation
from api.common.error_registry import DB_CONFLICTS, REGISTRY

__all__ = [
  "StructuredErrorEntry",
  "StructuredErrorRemediation",
  "conflict_code",
  "get_error_entry",
  "has_error_entry",
  "list_error_codes",
]


def conflict_code(db_message: Any) -> str:
  """The response code for a PT409 database refusal: its own code when the raised name is registered in
  DB_CONFLICTS, else the generic CONFLICT."""
  return db_message if isinstance(db_message, str) and db_message in DB_CONFLICTS else "CONFLICT"


def get_error_entry(code: str) -> StructuredErrorEntry | None:
  return REGISTRY.get(code)


def has_error_entry(code: str) -> bool:
  return code in REGISTRY


def list_error_codes() -> list[str]:
  """Every registered code, in the registry's order (test-only in Accounted)."""
  return list(REGISTRY)
