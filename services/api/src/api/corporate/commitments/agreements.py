"""Avtal and their expected payments (src/lib/commitments/agreements.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def list_agreements(ctx: OperationContext, filter_: Mapping[str, Any], today: str) -> OperationOutcome:
  """listAgreements: data {agreements}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/agreements.ts:listAgreements")


async def list_obligations(ctx: OperationContext, filter_: Mapping[str, Any], today: str) -> OperationOutcome:
  """listObligations: filter_ {from, to}; data {obligations}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/agreements.ts:listObligations")


async def create_agreement(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createAgreement. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/agreements.ts:createAgreement")


async def update_agreement(ctx: OperationContext, agreement_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """updateAgreement. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/agreements.ts:updateAgreement")


async def end_agreement(ctx: OperationContext, agreement_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """endAgreement. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/agreements.ts:endAgreement")
