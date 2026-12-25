"""Överavskrivningar (src/lib/bokslut/reserves/overavskrivningar-calculator.ts and overavskrivningar-service.ts).

Stub (PLAN 4.10): closing.api.08 ports the files."""

from typing import Any

from api.common.port_stub import PortStub


def propose_overavskrivningar(input_: dict[str, Any]) -> Any:
  raise PortStub("src/lib/bokslut/reserves/overavskrivningar-service.ts:proposeOveravskrivningar")


async def calculate_overavskrivningar(input_: dict[str, Any]) -> dict[str, Any]:
  """{status, proposal, warning, currentReserve, ...}; input: session, company_id, fiscal_period, entity_type (optional)."""
  raise PortStub("src/lib/bokslut/reserves/overavskrivningar-calculator.ts:calculateOveravskrivningar")
