"""The in-process event bus (PLAN 4.5). Stub for the parts other modules need before the events module lands
(PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


async def emit(event_type: str, payload: dict[str, Any]) -> None:
  """eventBus.emit({type, payload}): run the sync handlers registered for `event_type` in the transaction and
  enqueue the async ones."""
  raise PortStub("src/lib/events/bus.ts:eventBus.emit")
