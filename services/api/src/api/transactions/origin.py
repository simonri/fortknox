"""Transaction origin helpers (port of src/lib/transactions/origin.ts): rows the user created inside the app versus
rows fetched or imported from an external feed (bank sync, a bank-file upload).

An imported row is an external record of money that moved: it can be ignored, never deleted. The allowlist below is
of the known user-created sources; any other import_source (a feed added later included) counts as imported.
"""

from collections.abc import Mapping
from typing import Any

# import_source values produced by in-app creation flows. A None source (with no bank connection) is the plain
# manual-add path and is user-created too.
USER_CREATED_IMPORT_SOURCES: frozenset[str] = frozenset({"manual", "mcp"})


def is_imported_transaction(tx: Mapping[str, Any]) -> bool:
  """True when the row came from bank sync (a bank_connection_id) or a bank-file import (an import_source outside
  the user-created allowlist)."""
  if tx.get("bank_connection_id"):
    return True
  src = tx.get("import_source")
  if src is None:
    return False
  return src not in USER_CREATED_IMPORT_SOURCES
