"""The K10 underlag (IL 57 kap.) (src/lib/bolaget/owner-tax/k10.ts, corporate.api.03).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def load_k10_year(ctx: OperationContext, year: int) -> dict[str, Any]:
  """loadK10Year: {supported, owners, ...}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/k10.ts:loadK10Year")


async def save_k10_inputs(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """saveK10Inputs: input_ a K10InputsBody with income_year and party_id. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/k10.ts:saveK10Inputs")
