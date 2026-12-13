"""The server half of the proposal preview (src/lib/bookkeeping/proposal-preview.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.13 (proposal.test.ts's private-pick preview case); bookkeeping.api.15
ports it.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


def to_proposal_lines(transaction: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The engine's lines as the review's proposal lines, the bank leg marked as the settlement."""
  raise PortStub("src/lib/bookkeeping/proposal-preview.ts:toProposalLines")
