"""The in-process typed event bus (PLAN 4.5), the events module's to build. Stub (PLAN 4.10) for the emitters that
land before it."""

from typing import Any

from api.common.port_stub import PortStub


async def emit(event: dict[str, Any]) -> None:
  """eventBus.emit({type, payload}): sync handlers run in the transaction, async handlers are enqueued."""
  raise PortStub("src/lib/events/index.ts:eventBus.emit")
