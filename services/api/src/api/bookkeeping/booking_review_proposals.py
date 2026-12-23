"""Booking review rules on a bank row's suggestions (port of src/lib/booking-review/proposals.ts).

Stub (PLAN 4.10), needed by banking.delta.19 (api.transactions.propose); bookkeeping's delta holds the port.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


def mark_blocked_proposals(proposals: list[dict[str, Any]], tx: Mapping[str, Any], rules: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """markBlockedProposals: the row's proposals, each one a rule matches marked review_blocked. Without rules there is
  nothing to mark, which is all this branch can answer."""
  if not rules:
    return proposals
  raise PortStub("src/lib/booking-review/proposals.ts:markBlockedProposals")
