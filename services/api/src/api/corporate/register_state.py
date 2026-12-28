"""The aktiebok replayed from its entries (src/lib/bolaget/register-state.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


def replay_share_register(events: Sequence[Mapping[str, Any]], as_of: str | None = None) -> Any:
  """replayShareRegister: The holdings after the entries dated on or before `as_of` (all when None). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/register-state.ts:replayShareRegister")
