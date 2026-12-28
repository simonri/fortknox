"""A meeting follows its BankID signing request on read (port of src/lib/bolaget/meetings/signing-sync.ts, the pattern of the stock
count's sync_stock_count_signing): a completed request applies the elections to the roles and signs the minutes; a declined, cancelled or
expired one opens them again. A later read fills in the sealed copy if the seal was still running. A write the reader may not make (a
viewer) leaves the meeting as it was for the next writer's read."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast

import structlog
from sqlalchemy.exc import SQLAlchemyError

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.corporate.meetings import repository
from api.corporate.meetings.effects import apply_register_effects
from api.corporate.meetings.rules import DecisionShape
from api.corporate.meetings.store import after_meeting_change
from api.corporate.meetings.types import MeetingRecord

log = structlog.get_logger()


async def sync_meeting_signing(ctx: OperationContext, record: MeetingRecord) -> MeetingRecord:
  """The record as it now stands."""
  request_id = record["signing_request_id"]
  if not request_id or (record["status"] == "signed" and record["signed_document_id"]):
    return record
  try:
    async with ctx.session.begin_nested():
      request = await repository.signing_request(ctx.session, ctx.company_id, request_id)
  except SQLAlchemyError as error:
    log.warning("signing request unreadable for the meeting", meetingId=record["id"], message=str(error))
    return record
  try:
    async with ctx.session.begin_nested():
      moved = await _follow(ctx, record, request_id, request)
  except SQLAlchemyError as error:
    log.warning("meeting not synced with its signing request", meetingId=record["id"], message=str(error))
    return record
  return (await repository.meeting(ctx.session, ctx.company_id, record["id"]) if moved else None) or record


async def _follow(ctx: OperationContext, record: MeetingRecord, request_id: str, request: Any) -> bool:
  """Whether the meeting changed."""
  completed = request is not None and request.status == "completed"
  if record["status"] == "held":
    if completed:
      return await _sign(ctx, record, request_id, request)
    if request is not None and request.status == "open" and request.expires_at > datetime.now(UTC):
      return False
    await repository.update_meeting(ctx.session, ctx.company_id, record["id"], while_status="held", signing_request_id=None)
    return True
  if completed and request.signed_document_id:
    await repository.fill_signed_document(ctx.session, ctx.company_id, record["id"], str(request.signed_document_id))
    return True
  return False


async def _sign(ctx: OperationContext, record: MeetingRecord, request_id: str, request: Any) -> bool:
  decisions = await repository.decisions(ctx.session, ctx.company_id, record["id"])
  applied = await apply_register_effects(ctx, record, cast(Sequence[DecisionShape], decisions))
  if not applied.ok:
    log.warning("roles not updated from the signed minutes; the meeting stays held", meetingId=record["id"], code=applied.code)
    return False
  signers = await repository.signer_names(ctx.session, ctx.company_id, request_id)
  names = ", ".join(js_trim(" ".join(part for part in (given, surname) if part)) or name for name, given, surname in signers)
  updated = await repository.update_meeting(
    ctx.session,
    ctx.company_id,
    record["id"],
    while_status="held",
    status="signed",
    signed_at=request.completed_at or datetime.now(UTC),
    signature_names=js_slice(names, 1000) or None,
    signed_document_id=str(request.signed_document_id) if request.signed_document_id else None,
  )
  if updated is None:
    return False
  await after_meeting_change(ctx, record["id"])
  return True
