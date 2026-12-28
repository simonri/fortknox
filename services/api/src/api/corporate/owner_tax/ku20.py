"""KU20, interest to owners (src/lib/bolaget/owner-tax/ku20.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def load_ku20_status(ctx: OperationContext, year: int) -> Any:
  """loadKu20Status. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/ku20.ts:loadKu20Status")


async def generate_ku20_file(ctx: OperationContext, year: int) -> OperationOutcome:
  """generateKu20File: data {filename, xml, ...}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/ku20.ts:generateKu20File")
