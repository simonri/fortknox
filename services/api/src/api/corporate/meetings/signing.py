"""The minutes as a PDF, archived and signed two ways (port of src/lib/bolaget/meetings/signing.ts): with BankID where signing is open for
the company (the rollout and the plan; the archived PDF goes through api.signing like any document and the meeting follows the request,
signing_sync.py), or by hand: printed, signed on paper and the signed copy uploaded. Either way the elections take effect in the roles
first (effects.py) and the minutes are frozen from then on.

A stämma's PDF carries the aktiebok as of the meeting day as bilaga 2 (ABL 7:28). The archived copy (the one signed) always masks the
personnummer: the archive is readable by every member and the signers may not be members. A download for an owner or admin prints them in
full, as the aktiebok printout does."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from api.bookkeeping import document_service
from api.bookkeeping.document_content import validate_document_file
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import stockholm_wall_time_to_utc, today_iso_stockholm
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.corporate import pdf as corporate_pdf
from api.corporate import pdf_data, people, service, session, share_register
from api.corporate.capital.values import refused
from api.corporate.meetings import repository, view
from api.corporate.meetings.effects import apply_register_effects
from api.corporate.meetings.errors import MeetingError, meeting_failure, meeting_operation
from api.corporate.meetings.minutes_pdf import append_pdf, render_minutes_pdf
from api.corporate.meetings.minutes_pdf_data import build_minutes_pdf_data, minutes_filename
from api.corporate.meetings.rules import DecisionShape, is_stamma
from api.corporate.meetings.store import after_meeting_change
from api.corporate.meetings.types import MeetingRecord
from api.signing import requests


async def render_meeting_pdf(ctx: OperationContext, meeting: Mapping[str, Any], *, full_personnummer: bool) -> bytes:
  """The minutes PDF, with the aktiebok appended for a stämma. `meeting`: as get_meeting_view answers it."""
  company = await session.company_for_pdf(ctx.session, ctx.company_id)
  generated_at = today_iso_stockholm()
  data = build_minutes_pdf_data(meeting, company, generated_at)
  if not is_stamma(meeting["kind"]):
    return await render_minutes_pdf(data)

  register = await share_register.load_share_register_data(ctx, meeting["meeting_date"])
  roles = await service.load_roles(ctx, meeting["meeting_date"])
  full = await people.load_full_personnummer(ctx.session, ctx.company_id, list(register["parties"])) if full_personnummer else None
  aktiebok = await corporate_pdf.render_aktiebok_pdf(
    pdf_data.build_aktiebok_pdf_data(register, roles, company, full_personnummer=full, generated_at=generated_at)
  )
  return await append_pdf(await render_minutes_pdf(data, document_title=f"{meeting['title']} {company['name']}"), aktiebok)


async def _require_signable(ctx: OperationContext, meeting_id: str) -> MeetingRecord:
  """The meeting, held and not signed or out for signing."""
  record = await repository.meeting(ctx.session, ctx.company_id, meeting_id)
  if not record:
    raise MeetingError("CORPORATE_MEETING_NOT_FOUND")
  if record["status"] == "draft":
    raise MeetingError("CORPORATE_MEETING_NOT_HELD")
  if record["status"] == "signed":
    raise MeetingError("CORPORATE_MEETING_LOCKED")
  if record["signing_request_id"]:
    raise MeetingError("CORPORATE_MEETING_SIGNING_PENDING")
  return record


async def request_meeting_signatures(ctx: OperationContext, meeting_id: str) -> OperationOutcome:
  """Send the minutes for BankID signing: the PDF is archived, every signer (rules.py minutes_signers) gets a link by mail where the
  register has their address, else the answer carries their link. The minutes are frozen while the request runs and signed when it
  completes."""
  # No savepoint around it all: once the request is made its links are out, whatever happens to the meeting's row.
  try:
    refusal = await requests.signing_start_refusal(ctx.session, ctx.company_id)
    return refused(refusal) if refusal else await _request_signatures(ctx, await _require_signable(ctx, meeting_id))
  except Exception as error:
    return meeting_failure(error)


async def _request_signatures(ctx: OperationContext, record: MeetingRecord) -> OperationOutcome:
  meeting = await view.build_meeting_view(ctx, record)
  signers = meeting["signers"]
  if not signers:
    raise MeetingError("CORPORATE_MEETING_SIGNERS_MISSING")

  rendered = await render_meeting_pdf(ctx, meeting, full_personnummer=False)
  archived = await document_service.upload_document(
    ctx.session,
    ctx.user_id,
    ctx.company_id,
    {"name": minutes_filename(meeting), "buffer": rendered, "type": "application/pdf"},
    {"upload_source": "system", "extractionOwner": "none"},
  )
  parties = await people.load_register_parties(ctx.session, ctx.company_id, [s["party_id"] for s in signers])
  outcome: OperationOutcome = await requests.create_signing_request(
    ctx,
    {
      "document_id": str(archived["id"]),
      "title": f"{meeting['title']}, {meeting['meeting_date']}",
      "message": None,
      "expires_in_days": None,
      "send_email": True,
      "created_via": "app",
      "annual_report_version_id": None,
      "signers": [
        {
          "name": s["name"],
          "email": parties[s["party_id"]]["email"] if s["party_id"] in parties else None,
          "role_label": s["role_label"],
          "user_id": None,
          "personal_number": None,
          "annual_report_signature_id": None,
        }
        for s in signers
      ],
    },
  )
  if not outcome.ok or outcome.dry_run:
    return outcome
  async with ctx.session.begin_nested():
    await repository.update_meeting(
      ctx.session,
      ctx.company_id,
      record["id"],
      while_status="held",
      unless_signing=True,
      signing_request_id=str(outcome.data["signing_request_id"]),
      minutes_document_id=str(archived["id"]),
    )
  return outcome


@meeting_operation
async def sign_meeting_manually(ctx: OperationContext, meeting_id: str, input_: Mapping[str, Any]) -> OperationOutcome:
  """Signed by hand: the elections take effect in the roles, the scan (when there is one) is archived as the signed copy, and the minutes
  are frozen. `input_`: {signedOn, signatureNames (who signed, as the paper copy shows), file: {name, buffer, type} | None}."""
  record = await _require_signable(ctx, meeting_id)
  signed_on, today, file = input_["signedOn"], today_iso_stockholm(), input_.get("file")
  if not record["meeting_date"] <= signed_on <= today:
    return refused("BOLAGET_DATES_INVALID", "Underskriftsdagen kan inte vara före mötet eller framåt i tiden.")
  if file and (invalid := validate_document_file({"size": len(file["buffer"]), "type": file["type"]})):
    raise MeetingError("CORPORATE_MEETING_FILE_INVALID", details={"reason": invalid})

  decisions = await repository.decisions(ctx.session, ctx.company_id, record["id"])
  applied = await apply_register_effects(ctx, record, cast(Sequence[DecisionShape], decisions))
  if not applied.ok:
    return applied

  signed_document_id: str | None = None
  if file:
    metadata = {"upload_source": "file_upload", "extractionOwner": "none"}
    signed_document_id = str((await document_service.upload_document(ctx.session, ctx.user_id, ctx.company_id, file, metadata))["id"])
  signed = await repository.update_meeting(
    ctx.session,
    ctx.company_id,
    record["id"],
    while_status="held",
    unless_signing=True,
    status="signed",
    signed_at=datetime.now(UTC) if signed_on == today else stockholm_wall_time_to_utc(signed_on, "12:00"),
    signature_names=js_slice(js_trim(input_["signatureNames"]), 1000),
    signed_document_id=signed_document_id,
  )
  if signed is None:
    raise MeetingError("CORPORATE_MEETING_LOCKED")
  data = {
    "corporate_meeting_id": record["id"],
    "status": "signed",
    "signed_document_id": signed_document_id,
    "roles_added": applied.data["added"],
    "roles_ended": applied.data["ended"],
  }
  return OperationOutcome(ok=True, data=data, warnings=[*applied.warnings, *await after_meeting_change(ctx, record["id"])])
