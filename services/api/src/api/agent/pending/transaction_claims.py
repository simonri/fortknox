"""One bank row, one open proposal (src/lib/pending-operations/transaction-claims.ts): which bank rows a staged operation
would book. agent.api.25 ports the staging check over it (checkTransactionClaims, supersedeTransactionClaims)."""

from collections.abc import Mapping
from typing import Any


def claimed_transaction_ids(operation_type: str, params: Mapping[str, Any] | None) -> list[str]:
  """The bank rows an operation of this type would book; empty for every other type."""
  if not params:
    return []
  if operation_type == "categorize_transaction":
    ids: Any = [params.get("transaction_id")]
  elif operation_type == "bulk_book_transactions":
    ids = params.get("tx_ids")
  else:
    return []
  return [id_ for id_ in ids if isinstance(id_, str) and id_] if isinstance(ids, list) else []
