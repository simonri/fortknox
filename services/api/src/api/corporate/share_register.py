"""The aktiebok (ABL 5 kap.) (src/lib/bolaget/share-register.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def load_share_register_data(ctx: OperationContext, as_of: str | None = None) -> Any:
  """loadShareRegisterData: The register on a day (today when None): events, classes, parties, settings, holdings, totals. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/share-register.ts:loadShareRegisterData")


async def register_share_event(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """registerShareEvent: One new entry; input_ is a ShareEventIn with `created_via`. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/share-register.ts:registerShareEvent")


async def complete_share_register_setup(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """completeShareRegisterSetup: Takes a register that needs no further entry into use; input_ {expected_last_event_number}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/share-register.ts:completeShareRegisterSetup")


async def update_share_class(ctx: OperationContext, share_class_id: str, patch: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """updateShareClass: Changes a class; only the keys sent. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/share-register.ts:updateShareClass")


async def set_avstamningsbolag(ctx: OperationContext, value: bool) -> None:
  """setAvstamningsbolag: Whether the company is an avstämningsbolag (its register is then kept by Euroclear). Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/share-register.ts:setAvstamningsbolag")
