"""Ställda säkerheter and eventualförpliktelser (src/lib/commitments/securities.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def list_securities(ctx: OperationContext, *, balance_date: str | None = None) -> OperationOutcome:
  """listSecurities: data {securities, balance_date, note_texts}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/securities.ts:listSecurities")


async def create_security(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createSecurity. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/securities.ts:createSecurity")


async def update_security(ctx: OperationContext, security_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """updateSecurity. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/securities.ts:updateSecurity")
