"""The underlag a decision about a bank row stands on (port of src/lib/transactions/underlag-key.ts)."""

from collections.abc import Mapping
from typing import Any


def underlag_key_for(tx: Mapping[str, Any]) -> str | None:
  """underlagKeyFor: the document the row pins (transactions.document_id), or None without one. A stored read of the row
  (the agent's read_is_fresh) stands while the row still pins it; another underlag is a new question."""
  document_id = tx.get("document_id")
  return None if document_id is None else str(document_id)
