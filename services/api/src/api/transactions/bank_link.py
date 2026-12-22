"""The one "link a bank row to a posted verifikat" core (src/lib/transactions/bank-link.ts, banking.api.18).

Behaving stub (RULINGS 1) for reconciliation.delta.01: only isBankMovementEntry, which the match candidates route reads;
banking.api.18 ports the module.
"""

from collections.abc import Mapping
from typing import Any


def is_bank_movement_entry(entry: Mapping[str, Any]) -> bool:
  """isBankMovementEntry: can this verifikat be a bank row's movement? An opening balance predates the feed (a link to
  one is a permanent phantom difference) and a storno cancels a verifikat, so neither is a match candidate."""
  return entry.get("source_type") not in ("opening_balance", "storno")
