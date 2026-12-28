"""Meetings as the doors answer them (src/lib/bolaget/meetings/view.ts, corporate.api.03).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.port_stub import PortStub
from api.corporate.meetings.types import MeetingRecord


async def list_meetings_view(ctx: OperationContext, filter_: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  """listMeetingsView: filter_ {kind, fiscal_period_id}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/view.ts:listMeetingsView")


async def build_meeting_view(ctx: OperationContext, record: MeetingRecord) -> dict[str, Any]:
  """buildMeetingView: the full view of one meeting record, without following its signing request. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/view.ts:buildMeetingView")


async def get_meeting_view(ctx: OperationContext, meeting_id: str) -> dict[str, Any] | None:
  """getMeetingView. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/view.ts:getMeetingView")
