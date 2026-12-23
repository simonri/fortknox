"""The "link a bank row to a posted verifikat" core (src/lib/transactions/bank-link.ts, banking.api.18). Only
isBankMovementEntry so far, ported ahead by banking.delta.11 for the samlingsverifikat's dry run; reconciliation.delta.04
carries the whole core on its branch, with this function verbatim.
"""

from collections.abc import Mapping
from typing import Any


def is_bank_movement_entry(entry: Mapping[str, Any]) -> bool:
  """isBankMovementEntry: can this verifikat be a bank row's movement? An opening balance predates the feed (a link to
  one is a permanent phantom difference) and a storno cancels a verifikat, so neither is a match candidate, and neither
  may be named by id. A verifikat labelled opening_balance off a fiscal year's first day is listed among the verifikat
  without a bank row, but it stays refused here and at the write."""
  return entry.get("source_type") not in ("opening_balance", "storno")
