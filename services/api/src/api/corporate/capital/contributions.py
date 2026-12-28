"""Aktieägartillskott (K2 15.5-15.6) (src/lib/bolaget/capital/contributions.ts, corporate.api.01 (part 2)).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def create_shareholder_contribution(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createShareholderContribution. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/capital/contributions.ts:createShareholderContribution")
