"""Signing the minutes (ABL 7:49, 8:26) (src/lib/bolaget/meetings/signing.ts, corporate.api.03).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def render_meeting_pdf(ctx: OperationContext, view: Mapping[str, Any], *, full_personnummer: bool) -> bytes:
  """renderMeetingPdf. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/signing.ts:renderMeetingPdf")


async def request_meeting_signatures(ctx: OperationContext, meeting_id: str) -> OperationOutcome:
  """requestMeetingSignatures: BankID signature requests. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/signing.ts:requestMeetingSignatures")


async def sign_meeting_manually(ctx: OperationContext, meeting_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """signMeetingManually: input_ {signedOn, signatureNames, file: {name, buffer, type} | None}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/meetings/signing.ts:signMeetingManually")
