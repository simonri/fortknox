"""The assistant's stored reads of bank rows, as the proposals ask for them (port of src/lib/transactions/assistant-reads.ts):
the plug-in point through which the agent block answers, so the bank side never imports it. The agent keeps one read per row
(transaction_assistant_reads) and says what it proposes; where that proposal ranks among the row's others, and what it
contests, stays with the proposals (propose).

The agent answers in api.agent.bank_reads; the static wiring is api.common.composition.assistant_reads. A read is a
transaction_assistant_reads row, a transaction its row and a proposal a BookingProposal, each as a dict.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class AssistantReads:
  load: Callable[[AsyncSession, UUID | str, Sequence[str]], Awaitable[dict[str, dict[str, Any]]]]
  """load(session, company_id, transaction_ids): the stored reads for these rows, keyed by transaction id."""
  is_fresh: Callable[[Mapping[str, Any], Mapping[str, Any]], bool]
  """is_fresh(read, tx): whether a read still stands for the row (it pins the document the read was made with)."""
  proposal: Callable[[Mapping[str, Any], Mapping[str, Any], str | None], dict[str, Any] | None]
  """proposal(read, tx, entity_type): the read as a row proposal; None when the assistant found nothing that fits."""
