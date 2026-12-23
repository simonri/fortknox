"""The server half of the proposal preview (src/lib/bookkeeping/proposal-preview.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.13 (proposal.test.ts's private-pick preview case) and bookkeeping.api.13
(POST /bookkeeping/proposal-preview); bookkeeping.api.15 ports it.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


def to_proposal_lines(transaction: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The engine's lines as the review's proposal lines, the bank leg marked as the settlement."""
  raise PortStub("src/lib/bookkeeping/proposal-preview.ts:toProposalLines")


async def preview_proposal_lines(session: AsyncSession, company_id: UUID, log: Any, request: Mapping[str, Any]) -> dict[str, Any]:
  """previewProposalLines: `{ok: True, lines}` (the proposal's lines as to_proposal_lines shows them), or the refusal the
  booking would answer it with, `{ok: False, code, details?, message?: {sv, en?}}`. `request` is the parsed
  ProposalPreviewSchema: `{transaction_id, booking}`, `{amount, template_id}` or `{amount, pair}`. Writes nothing."""
  raise PortStub("src/lib/bookkeeping/proposal-preview.ts:previewProposalLines")
