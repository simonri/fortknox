"""Meetings, decisions and minutes (ports of src/app/api/bolaget/meetings/**/route.ts): bolagsstämma and styrelse (ABL 7
kap., 8:24-26). Behind the 'all' gate."""

from typing import Annotated, Any

from fastapi import Request
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import Response

from api.agent.corporate_meetings_inputs import CreateMeetingIn, DecisionBody, MeetingPatchBody
from api.common.invariants.uuid import is_uuid
from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodModel, ZString, max_len, min_len, safe_parse, trim
from api.corporate.http import data_response, is_dry_run, outcome_response, pdf_response, read_body, refusal
from api.corporate.meetings import minutes_pdf_data, signing, store, view
from api.corporate.meetings.types import MEETING_KINDS
from api.corporate.router import router
from api.corporate.session import bolaget_gate_response, caller_is_company_admin, operation_context
from api.documents.upload_types import declared_document_type
from api.transactions.search_params import search_param


@router.get("/bolaget/meetings", summary="The company's meetings", response_model=None)
@with_route_context("bolaget.meetings")
async def list_meetings(request: Request, ctx: RouteContext) -> Response:
  """?kind=&fiscal_period_id="""
  if gate := await bolaget_gate_response(ctx):
    return gate
  kind = search_param(request, "kind")
  fiscal_period_id = search_param(request, "fiscal_period_id")
  if (kind and kind not in MEETING_KINDS) or (fiscal_period_id and not is_uuid(fiscal_period_id)):
    return refusal(ctx, "VALIDATION_ERROR")
  return data_response({"meetings": await view.list_meetings_view(operation_context(ctx), {"kind": kind, "fiscal_period_id": fiscal_period_id})})


@router.post("/bolaget/meetings", summary="Plan a meeting, an årsstämma prefilled", status_code=201, response_model=None)
@with_route_context("bolaget.meeting_create", require_write=True)
async def create_meeting(request: Request, ctx: RouteContext) -> Response:
  """?dry_run=true previews."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, CreateMeetingIn)
  if isinstance(body, Response):
    return body
  outcome = await store.create_meeting(operation_context(ctx), body, dry_run=is_dry_run(request))
  return outcome_response(outcome, ctx, status_code=201, warnings=True)


@router.get("/bolaget/meetings/{meeting_id}", summary="One meeting with its minutes", response_model=None)
@with_route_context("bolaget.meeting")
async def get_meeting(ctx: RouteContext, meeting_id: str) -> Response:
  """In step with its signing."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  meeting = await view.get_meeting_view(operation_context(ctx), meeting_id)
  return data_response(meeting) if meeting else refusal(ctx, "CORPORATE_MEETING_NOT_FOUND")


@router.patch("/bolaget/meetings/{meeting_id}", summary="Change a meeting whose minutes are unsigned", response_model=None)
@with_route_context("bolaget.meeting_update", require_write=True)
async def update_meeting(request: Request, ctx: RouteContext, meeting_id: str) -> Response:
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, MeetingPatchBody)
  if isinstance(body, Response):
    return body
  if body.get("attendees") is not None:
    body["attendees"] = [{**a, "party_id": a.get("party_id")} for a in body["attendees"]]
  return outcome_response(await store.update_meeting(operation_context(ctx), meeting_id, body, dry_run=False), ctx, warnings=True)


@router.delete("/bolaget/meetings/{meeting_id}", summary="Delete a draft meeting", response_model=None)
@with_route_context("bolaget.meeting_delete", require_write=True)
async def delete_meeting(ctx: RouteContext, meeting_id: str) -> Response:
  """Held and signed minutes are kept."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  return outcome_response(await store.delete_meeting(operation_context(ctx), meeting_id), ctx)


@router.post("/bolaget/meetings/{meeting_id}/bankid", summary="Send the minutes for BankID signing", status_code=201, response_model=None)
@with_route_context("bolaget.meeting_bankid", require_write=True)
async def request_meeting_bankid(ctx: RouteContext, meeting_id: str) -> Response:
  """Where signing is open for the company (FORTKNOX_SIGNING_ENABLED and the plan). The PDF is archived; the signers get a
  link by mail, or the answer carries the link of a signer without an address. The minutes are frozen while the request runs
  and signed when it completes."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  return outcome_response(await signing.request_meeting_signatures(operation_context(ctx), meeting_id), ctx, status_code=201)


@router.post("/bolaget/meetings/{meeting_id}/decisions", summary="Add or change a decision", status_code=201, response_model=None)
@with_route_context("bolaget.meeting_decision", require_write=True)
async def record_decision(request: Request, ctx: RouteContext, meeting_id: str) -> Response:
  """201 for a new decision, 200 for a changed one."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  body = await read_body(request, DecisionBody)
  if isinstance(body, Response):
    return body
  outcome = await store.record_decision(operation_context(ctx), {**body, "corporate_meeting_id": meeting_id}, dry_run=False)
  return outcome_response(outcome, ctx, status_code=201 if outcome.created else 200, warnings=True)


@router.delete("/bolaget/meetings/{meeting_id}/decisions/{decision_id}", summary="Remove a paragraph from unsigned minutes", response_model=None)
@with_route_context("bolaget.meeting_decision_delete", require_write=True)
async def delete_decision(ctx: RouteContext, meeting_id: str, decision_id: str) -> Response:
  """The rest are renumbered."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  return outcome_response(await store.delete_decision(operation_context(ctx), meeting_id, decision_id), ctx)


@router.post("/bolaget/meetings/{meeting_id}/hold", summary="Mark the meeting as held", response_model=None)
@with_route_context("bolaget.meeting_hold", require_write=True)
async def hold_meeting(request: Request, ctx: RouteContext, meeting_id: str) -> Response:
  """?dry_run=true previews."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  return outcome_response(await store.hold_meeting(operation_context(ctx), meeting_id, dry_run=is_dry_run(request)), ctx, warnings=True)


@router.get("/bolaget/meetings/{meeting_id}/pdf", summary="The minutes as a PDF", response_model=None)
@with_route_context("bolaget.meeting_pdf")
async def get_meeting_pdf(ctx: RouteContext, meeting_id: str) -> Response:
  """With the röstlängd and, for a stämma, the aktiebok as of the meeting day (ABL 7:28, 7:48). An owner or admin gets the
  aktiebok with full personnummer, as the aktiebok printout; everyone else masked."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  op = operation_context(ctx)
  meeting = await view.get_meeting_view(op, meeting_id)
  if not meeting:
    return refusal(ctx, "CORPORATE_MEETING_NOT_FOUND")
  is_admin = await caller_is_company_admin(ctx.session, ctx.user.id, ctx.company_id, ctx.role)
  rendered = await signing.render_meeting_pdf(op, meeting, full_personnummer=is_admin)
  return pdf_response(rendered, minutes_pdf_data.minutes_filename(meeting))


class SignMeetingSchema(ZodModel):
  signed_on: SaneIsoDate
  signature_names: Annotated[ZString, trim(), min_len(1), max_len(1000)]


def _form_value(form: FormData, name: str) -> Any:
  """FormData.get: the first value of a repeated field, null when absent."""
  values = form.getlist(name)
  return values[0] if values else None


async def _multipart(request: Request) -> FormData | None:
  """`request.formData()`, None where it throws: a body that is not a form, or a broken one."""
  content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
  if content_type not in ("multipart/form-data", "application/x-www-form-urlencoded"):
    return None
  try:
    return await request.form()
  except HTTPException:
    return None


@router.post("/bolaget/meetings/{meeting_id}/sign", summary="The minutes signed on paper", response_model=None)
@with_route_context("bolaget.meeting_sign", require_write=True)
async def sign_meeting(request: Request, ctx: RouteContext, meeting_id: str) -> Response:
  """multipart/form-data: `signed_on` (YYYY-MM-DD), `signature_names` (who signed) and, optionally, `file`: the signed
  minutes scanned, archived as the signed copy. The elections take effect in the roles and the minutes are frozen."""
  if gate := await bolaget_gate_response(ctx):
    return gate
  form = await _multipart(request)
  if form is None:
    # Not a multipart body: the caller's mistake, answered as such.
    return refusal(ctx, "VALIDATION_ERROR", {"reason": "multipart form expected"})
  parsed = safe_parse(SignMeetingSchema, {name: _form_value(form, name) for name in ("signed_on", "signature_names")})
  if not parsed.success:
    return refusal(ctx, "VALIDATION_ERROR", {"issues": [{"field": ".".join(str(p) for p in i.path), "message": i.message} for i in parsed.error.issues]})
  upload = _form_value(form, "file")
  file = None
  if isinstance(upload, UploadFile) and (content := await upload.read()):
    name = upload.filename or ""
    file = {"name": name, "buffer": content, "type": declared_document_type({"name": name, "type": upload.content_type or ""})}
  input_ = {"signedOn": parsed.data.signed_on, "signatureNames": parsed.data.signature_names, "file": file}
  return outcome_response(await signing.sign_meeting_manually(operation_context(ctx), meeting_id, input_), ctx, warnings=True)
