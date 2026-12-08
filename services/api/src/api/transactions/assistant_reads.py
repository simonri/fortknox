"""The bank rows' proposals' plug-in point for the assistant's stored reads (src/lib/transactions/assistant-reads.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.assistant_reads answers it before
banking.api.17 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class AssistantReads:
  load: Callable[..., Awaitable[Any]]
  """load(session, company_id, transaction_ids) -> transaction id -> read."""
  is_fresh: Callable[[Any, Any], bool]
  """is_fresh(read, tx)."""
  proposal: Callable[[Any, Any, Any], Any]
  """proposal(read, tx, entity_type) -> a BookingProposal, or None."""
