"""KU31, dividends to owners (SFL 24 kap.) (src/lib/bolaget/capital/ku31.ts, corporate.api.02).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def load_ku31_status(ctx: OperationContext, year: int) -> Any:
  """loadKu31Status. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/ku31.ts:loadKu31Status")


async def save_ku31_settings(ctx: OperationContext, year: int, input_: Mapping[str, Any]) -> OperationOutcome:
  """saveKu31Settings: input_ a Ku31SettingsBody. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/ku31.ts:saveKu31Settings")


async def generate_ku31_file(ctx: OperationContext, year: int) -> OperationOutcome:
  """generateKu31File: data {filename, xml, ...}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/ku31.ts:generateKu31File")
