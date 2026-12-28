"""The Autogiro page's routes (ports of src/app/api/invoices/autogiro/..., invoicing.api.15), registered on the invoices
router:

  GET   /invoices/autogiro                               the page: agreement, mandates, what to debit, debits and files
  PUT   /invoices/autogiro/settings                      the company's agreement (Kundnummer and receiving bankgiro)
  GET   /invoices/autogiro/mandates?customer_id=         one customer's mandates (the customer card)
  POST  /invoices/autogiro/mandates                      register a mandate the customer already gave
  PATCH /invoices/autogiro/mandates/{id}                 link a payer to its customer, or unlink it
  POST  /invoices/autogiro/mandates/{id}/cancel          stop debiting it and write the cancellation file
  POST  /invoices/autogiro/debit-files                   write the payment file for the bank
  POST  /invoices/autogiro/debit-files/{id}/withdraw     take back a file Bankgirot has not reported on
  GET   /invoices/autogiro/files/{id}                    download a stored file
  POST  /invoices/autogiro/reports                       read a report from Bankgirot
  POST  /invoices/autogiro/settle                        settle debits whose day has come without a report

AUTOGIRO_COMPANY_IDS gates only starting (settings, new mandates, debit files): what a company holds stays readable, and a
customer who leaves must always be able to stop. No seal key: the company uploads the files in its own bank, which signs
them.
"""

import base64
import json
import re
from typing import Annotated, Any
from uuid import UUID

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.common.api_schemas._shared import Uuid
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len, trim
from api.invoices import autogiro_report, autogiro_service
from api.invoices.autogiro_flag import is_autogiro_enabled
from api.invoices.autogiro_writer import encode_autogiro_file
from api.invoices.endpoints import _is_zod_uuid, _json, router
from api.sie import service as sie_service
from api.sie.shared.encoding import decode_file_content

_MAX_REPORT_BYTES = 10 * 1024 * 1024


class AutogiroSettingsBody(ZodModel):
  # Kundnummer at Bankgirot, from the Autogiro agreement.
  customer_number: Annotated[ZString, trim(), min_len(1), max_len(10)]
  # The bankgiro the debits are credited to.
  bankgiro: Annotated[ZString, trim(), min_len(7), max_len(12)]


class AutogiroMandatesQuery(ZodModel):
  customer_id: Uuid


class AddAutogiroMandateBody(ZodModel):
  customer_id: Uuid
  # The betalarnummer the customer's mandate has at Bankgirot.
  payer_number: Annotated[ZString, trim(), min_len(1), max_len(20)]


class LinkAutogiroMandateBody(ZodModel):
  customer_id: Uuid | None


class CreateDebitFileBody(ZodModel):
  # The invoices to debit; omitted: every invoice that can go in now.
  invoice_ids: Annotated[list[Uuid], min_len(1), max_len(300)] = OMIT


def _refuse(ctx: RouteContext, code: str, details: Any = UNDEFINED) -> Response:
  return error_response_from_code(code, ctx.log, request_id=ctx.request_id, details=details)


def _failure(ctx: RouteContext, result: dict[str, Any]) -> Response:
  return _refuse(ctx, result["code"], result.get("details", UNDEFINED))


@router.get("/invoices/autogiro", summary="Get the Autogiro overview", response_model=None)
@with_route_context("autogiro.overview")
async def get_autogiro_overview(request: Request, ctx: RouteContext) -> Response:
  overview = await autogiro_service.load_autogiro_overview(ctx.session, ctx.company_id, today_iso_stockholm())
  return _json({"data": {"enabled": is_autogiro_enabled(ctx.company_id), "overview": overview}})


@router.put("/invoices/autogiro/settings", summary="Save the Autogiro agreement", response_model=None)
@with_route_context("autogiro.settings", require_write=True)
async def put_autogiro_settings(request: Request, ctx: RouteContext) -> Response:
  if not is_autogiro_enabled(ctx.company_id):
    return _refuse(ctx, "AUTOGIRO_NOT_ENABLED")
  try:
    body = await validate_body(request, AutogiroSettingsBody, log=ctx.log, operation="autogiro.settings")
  except ValidationFailed as e:
    return e.response
  result = await autogiro_service.save_autogiro_settings(ctx.session, ctx.company_id, {"customer_number": body.customer_number, "bankgiro": body.bankgiro})
  return _json({"data": {"settings": result["settings"]}}) if result["ok"] else _failure(ctx, result)


@router.get("/invoices/autogiro/mandates", summary="List a customer's Autogiro mandates", response_model=None)
@with_route_context("autogiro.mandates.list")
async def list_autogiro_mandates(request: Request, ctx: RouteContext) -> Response:
  """One customer's mandates, newest first, and whether the company can add one (`enabled`, `settings_ready`)."""
  try:
    query = validate_query(request.query_params, AutogiroMandatesQuery, log=ctx.log, operation="autogiro.mandates.list")
  except ValidationFailed as e:
    return e.response
  settings = await autogiro_service.load_autogiro_settings(ctx.session, ctx.company_id)
  mandates = await autogiro_service.load_customer_mandates(ctx.session, ctx.company_id, query.customer_id)
  return _json({"data": {"enabled": is_autogiro_enabled(ctx.company_id), "settings_ready": settings is not None, "mandates": mandates}})


@router.post("/invoices/autogiro/mandates", summary="Register an existing Autogiro mandate", response_model=None)
@with_route_context("autogiro.mandates.add", require_write=True)
async def add_autogiro_mandate(request: Request, ctx: RouteContext) -> Response:
  if not is_autogiro_enabled(ctx.company_id):
    return _refuse(ctx, "AUTOGIRO_NOT_ENABLED")
  try:
    body = await validate_body(request, AddAutogiroMandateBody, log=ctx.log, operation="autogiro.mandates.add")
  except ValidationFailed as e:
    return e.response
  result = await autogiro_service.add_existing_mandate(ctx.session, ctx.company_id, {"customer_id": body.customer_id, "payer_number": body.payer_number})
  return _json({"data": {"mandate": result["mandate"]}}, 201) if result["ok"] else _failure(ctx, result)


@router.patch("/invoices/autogiro/mandates/{mandate_id}", summary="Link an Autogiro mandate to a customer", response_model=None)
@with_route_context("autogiro.mandates.link", require_write=True)
async def link_autogiro_mandate(request: Request, ctx: RouteContext, mandate_id: str) -> Response:
  """The customer's drafts follow (the mandate trigger)."""
  if not _is_zod_uuid(mandate_id):
    return _refuse(ctx, "VALIDATION_ERROR")
  try:
    body = await validate_body(request, LinkAutogiroMandateBody, log=ctx.log, operation="autogiro.mandates.link")
  except ValidationFailed as e:
    return e.response
  result = await autogiro_service.link_mandate(ctx.session, ctx.company_id, mandate_id, body.customer_id)
  return _json({"data": {"mandate": result["mandate"]}}) if result["ok"] else _failure(ctx, result)


@router.post("/invoices/autogiro/mandates/{mandate_id}/cancel", summary="Cancel an Autogiro mandate", response_model=None)
@with_route_context("autogiro.mandates.cancel", require_write=True)
async def cancel_autogiro_mandate(request: Request, ctx: RouteContext, mandate_id: str) -> Response:
  if not _is_zod_uuid(mandate_id):
    return _refuse(ctx, "VALIDATION_ERROR")
  result = await autogiro_service.cancel_mandate(ctx.session, ctx.company_id, ctx.user.id, mandate_id, today_iso_stockholm())
  return _json({"data": {"mandate": result["mandate"], "file": result["file"]}}) if result["ok"] else _failure(ctx, result)


@router.post("/invoices/autogiro/debit-files", summary="Write an Autogiro debit file", response_model=None)
@with_route_context("autogiro.debit_file.create", require_write=True)
async def create_autogiro_debit_file(request: Request, ctx: RouteContext) -> Response:
  """One debit per invoice on its payment day (the due date, at least 8 banking days after the invoice went out), stored for
  download. An invoice that cannot go in is returned in `skipped` with its reason."""
  if not is_autogiro_enabled(ctx.company_id):
    return _refuse(ctx, "AUTOGIRO_NOT_ENABLED")
  try:
    body = await validate_body(request, CreateDebitFileBody, log=ctx.log, operation="autogiro.debit_file.create")
  except ValidationFailed as e:
    return e.response
  invoice_ids = body.invoice_ids if "invoice_ids" in body.model_fields_set else None
  result = await autogiro_service.create_debit_file(ctx.session, ctx.company_id, ctx.user.id, {"invoice_ids": invoice_ids, "today": today_iso_stockholm()})
  if not result["ok"]:
    return _failure(ctx, result)
  ctx.log.info("autogiro debit file written", debits=result["debits"], skipped=len(result["skipped"]))
  return _json({"data": {key: result[key] for key in ("file", "debits", "total", "skipped")}}, 201)


@router.post("/invoices/autogiro/debit-files/{file_id}/withdraw", summary="Withdraw an Autogiro debit file", response_model=None)
@with_route_context("autogiro.debit_file.withdraw", require_write=True)
async def withdraw_autogiro_debit_file(request: Request, ctx: RouteContext, file_id: str) -> Response:
  """The file's debits become cancelled so the invoices can go into a new file, refused once Bankgirot has reported on any of
  them. It does not stop a file already uploaded in the bank (Autogiro Online does)."""
  if not _is_zod_uuid(file_id):
    return _refuse(ctx, "VALIDATION_ERROR")
  result = await autogiro_service.withdraw_debit_file(ctx.session, ctx.company_id, file_id)
  return _json({"data": {"cancelled": result["cancelled"]}}) if result["ok"] else _failure(ctx, result)


@router.get("/invoices/autogiro/files/{file_id}", summary="Download a stored Autogiro file", response_model=None)
@with_route_context("autogiro.file.download")
async def download_autogiro_file(request: Request, ctx: RouteContext, file_id: str) -> Response:
  """A debit or cancellation file for the bank, or a report read, as the ISO 8859-1 text Bankgirot reads. Mandate reports and
  answers carry personal data and are never stored."""
  if not _is_zod_uuid(file_id):
    return _refuse(ctx, "VALIDATION_ERROR")
  result = await autogiro_service.load_stored_file(ctx.session, ctx.company_id, file_id)
  if not result["ok"]:
    return _failure(ctx, result)
  filename = re.sub(r"[^A-Za-z0-9_.-]", "_", result["filename"])
  return Response(
    encode_autogiro_file(result["content"]),
    headers={
      "Content-Type": "text/plain; charset=ISO-8859-1",
      "Content-Disposition": f'attachment; filename="{filename}"',
      "Cache-Control": "no-store",
    },
  )


def _decisions(raw: Any) -> dict[str, str] | None:
  """The internet-bank mandates report's `decisions` field; ValueError when it is not {payer number: approve | reject}."""
  if not isinstance(raw, str) or not raw.strip():
    return None
  value = json.loads(raw)
  if not isinstance(value, dict) or not all(re.fullmatch(r"[0-9]{1,16}", k) and v in ("approve", "reject") for k, v in value.items()):
    raise ValueError("decisions")
  return value


@router.post("/invoices/autogiro/reports", summary="Read an Autogiro report from Bankgirot", response_model=None)
@with_route_context("autogiro.report.import", require_write=True)
async def import_autogiro_report(request: Request, ctx: RouteContext) -> Response:
  """FormData: `file`, `apply` ("true" writes; anything else previews), and for the internet-bank mandates report `decisions`
  (JSON: payer number to "approve" | "reject").

  A payment specification's debited deposits are then attached to the bank rows that are those deposits, exactly as a BG Max
  deposit specification is: each invoice gets its payment suggested by its OCR and the person confirms the batch allocation.
  A deposit whose bank row has not synced yet attaches when the same file is uploaded again: the report is read once, its
  deposits as often as it takes.

  The answer to internet-bank mandates carries the payers' accounts and personnummer: it is returned here, base64 of the
  ISO 8859-1 bytes, and never stored."""
  form = await request.form()
  file = form.get("file")
  apply = form.get("apply") == "true"
  if not isinstance(file, UploadFile):
    return _refuse(ctx, "BANK_FILE_NO_FILE")
  data = await file.read()
  if len(data) > _MAX_REPORT_BYTES:
    return _refuse(ctx, "BANK_FILE_TOO_LARGE", {"sizeMb": int(len(data) / 1024 / 1024 + 0.5)})
  try:
    decisions = _decisions(form.get("decisions"))
  except ValueError:
    return _refuse(ctx, "VALIDATION_ERROR", {"field": "decisions"})

  result = await autogiro_report.import_autogiro_report(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    content=decode_file_content(data),
    filename=file.filename or None,
    apply=apply,
    today=today_iso_stockholm(),
    decisions=decisions,
  )
  if not result["ok"]:
    return _failure(ctx, result)
  answer_file, settlement = result["answer_file"], result["settlement"]
  outcome = {key: value for key, value in result.items() if key not in ("ok", "settlement", "answer_file")}
  attached = None
  if apply and settlement:
    summary = await _attach(ctx, settlement)
    attached = {key: summary[key] for key in ("deposits", "matched_deposits", "matched_payments", "no_row", "ambiguous", "ready_rows")}
  if apply:
    ctx.log.info("autogiro report read", kind=outcome["kind"], debits=len(outcome["debits"]), mandates=len(outcome["mandates"]), attached=attached)
  answer = None
  if answer_file:
    answer = {
      "filename": answer_file["filename"],
      "content_base64": base64.b64encode(encode_autogiro_file(answer_file["content"])).decode("ascii"),
    }
  return _json({"data": {**outcome, "filename": file.filename, "settlement": attached, "answer_file": answer}})


async def _attach(ctx: RouteContext, deposits: list[dict[str, Any]]) -> dict[str, Any]:
  company_id: UUID = ctx.company_id
  return await sie_service.attach_bg_max_deposits(ctx.session, company_id=company_id, user_id=ctx.user.id, deposits=deposits, apply=True)


@router.post("/invoices/autogiro/settle", summary="Settle Autogiro debits without a report", response_model=None)
@with_route_context("autogiro.settle", require_write=True)
async def settle_autogiro_debits(request: Request, ctx: RouteContext) -> Response:
  """For a company that reads its reports in Autogiro Online. Each day's debits are offered to the bank rows as one deposit; a
  row with exactly that amount takes them, each invoice gets its payment suggested by OCR, and those debits become debited. A
  day where one debit failed has another sum and waits for the report."""
  own = await autogiro_report.deposits_from_own_debits(ctx.session, ctx.company_id, today_iso_stockholm())
  if own.get("ok") is False:
    return _failure(ctx, own)
  deposits, debit_ids = own["deposits"], own["debit_ids"]
  if not deposits:
    return _json({"data": {"days": 0, "matched_days": 0, "debited": 0, "ready_rows": 0, "no_row": 0, "ambiguous": 0}})
  summary = await _attach(ctx, deposits)
  debited = 0
  for outcome, ids, deposit in zip(summary["outcomes"], debit_ids, deposits, strict=True):
    if outcome["status"] != "matched":
      continue
    await autogiro_report.mark_debits_debited(ctx.session, ctx.company_id, ids, deposit["date"])
    debited += len(ids)
  ctx.log.info("autogiro settled from own debits", days=len(deposits), matched=summary["matched_deposits"], debited=debited)
  return _json(
    {
      "data": {
        "days": len(deposits),
        "matched_days": summary["matched_deposits"],
        "debited": debited,
        "ready_rows": summary["ready_rows"],
        "no_row": summary["no_row"],
        "ambiguous": summary["ambiguous"],
      }
    }
  )
