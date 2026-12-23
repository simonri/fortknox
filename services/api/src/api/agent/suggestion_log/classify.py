"""What a decision on a bank line says about the suggestions on offer (src/lib/suggestion-log/classify.ts).

Stub (PLAN 4.10), needed by banking.delta.15 (propose-auto-learned.test.ts, propose-precedent.test.ts); agent.api.26 ports it.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


def offered_suggestions(proposals: Sequence[Mapping[str, Any]], read: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """offeredSuggestions: the row's proposals as the log records them, {offered, suggestions: [{source, source_id, rank,
  evidence, ...}]}."""
  raise PortStub("src/lib/suggestion-log/classify.ts:offeredSuggestions")
