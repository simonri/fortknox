"""Changes of aktiekapital (ABL 12, 13 and 20 kap.) (src/lib/bolaget/capital/capital-changes.ts, corporate.api.01 (part 2)).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def create_capital_change(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createCapitalChange: input_ a CapitalChangeCreateIn. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/capital-changes.ts:createCapitalChange")


async def book_capital_change(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """bookCapitalChange: input_ a CapitalChangeBookBody with capital_change_id. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/capital-changes.ts:bookCapitalChange")
