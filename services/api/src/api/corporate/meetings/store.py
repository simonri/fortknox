"""Meetings and decisions, written (src/lib/bolaget/meetings/store.ts, corporate.api.03).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def create_meeting(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createMeeting. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/store.ts:createMeeting")


async def update_meeting(ctx: OperationContext, meeting_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """updateMeeting: Only the keys sent. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/store.ts:updateMeeting")


async def delete_meeting(ctx: OperationContext, meeting_id: str) -> OperationOutcome:
  """deleteMeeting. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/store.ts:deleteMeeting")


async def hold_meeting(ctx: OperationContext, meeting_id: str, *, dry_run: bool) -> OperationOutcome:
  """holdMeeting. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/store.ts:holdMeeting")


async def record_decision(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """recordDecision: input_ a RecordDecisionIn; `created` says whether it is a new decision. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/store.ts:recordDecision")


async def delete_decision(ctx: OperationContext, meeting_id: str, decision_id: str) -> OperationOutcome:
  """deleteDecision. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/store.ts:deleteDecision")
