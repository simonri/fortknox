"""The reconciliation routes (src/app/api/reconciliation/**/route.ts), at their paths minus /api (PLAN 1 decision 4).

GET    /reconciliation/accounts/{accountKey}/attachments                  the underlag of one balansdag
POST   /reconciliation/accounts/{accountKey}/attachments                  attach one file (multipart)
GET    /reconciliation/accounts/{accountKey}/attachments/{attachmentId}   the file itself, inline
DELETE /reconciliation/accounts/{accountKey}/attachments/{attachmentId}   stamp it removed (the file and row stay)
POST   /reconciliation/bank/mark-opening-balance                          re-tag a bank voucher as the IB
POST   /reconciliation/bank/confirm-suggestions                           confirm or reject sweep suggestions
POST   /reconciliation/bank/link                                          link a transaction to one or several verifikat
POST   /reconciliation/bank/run                                           auto-reconcile one account, or sweep them all
GET    /reconciliation/bank/unmatched-entries                             match candidates, optionally ranked
"""

from typing import Annotated

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.responses import Response

from api.bookkeeping import service as bookkeeping
from api.common.api_schemas.periods import MarkOpeningBalanceSchema
from api.common.error_messages import get_error_message
from api.common.file_response import file_response
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZodModel, ZString, max_len, safe_parse
from api.reconciliation import attachments, attachments_store
from api.reconciliation.routing import error_response as _error
from api.reconciliation.routing import json_response as _json
from api.reconciliation.routing import router, search_param
from api.reconciliation.schemas import is_account_key
from api.sie import service as sie_service

__all__ = ["router", "search_param"]


# ── Underlag (attachments) ──────────────────────────────────────────────────────────────────────────────────────────


@router.get("/reconciliation/accounts/{accountKey}/attachments", summary="List a balansdag's underlag", response_model=None)
@with_route_context("reconciliation.accounts.attachments.list")
async def list_attachments(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """?through_date= (required); ?include_removed=1 adds the removed files with their stamp."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  through_date = search_param(request, "through_date") or ""
  if not is_iso_date_shaped(through_date):
    return _error("through_date (ÅÅÅÅ-MM-DD) krävs", 400)
  rows = await attachments.list_attachments(
    ctx.session, ctx.company_id, accountKey, through_date, include_removed=search_param(request, "include_removed") == "1"
  )
  return _json({"data": {"attachments": rows}})


@router.post("/reconciliation/accounts/{accountKey}/attachments", summary="Attach underlag to a balansdag", response_model=None)
@with_route_context("reconciliation.accounts.attachments.create", require_write=True)
async def create_attachment(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """Multipart: `file`, `through_date` and optional `note`."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  # Request.formData() throws for a body that is neither multipart nor urlencoded; Starlette answers an empty form.
  content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
  try:
    if content_type not in ("multipart/form-data", "application/x-www-form-urlencoded"):
      raise ValueError(content_type)
    form = await request.form()
  except Exception:
    return _error("Ogiltig uppladdning: förväntade multipart/form-data", 400)
  file = form.get("file")
  through_date_raw = form.get("through_date")
  # `String(form.get('through_date') ?? '')`: a file in that field reads as "[object File]".
  through_date = "" if through_date_raw is None else through_date_raw if isinstance(through_date_raw, str) else "[object File]"
  note_raw = form.get("note")
  note = note_raw if isinstance(note_raw, str) else None
  if not isinstance(file, UploadFile):
    return _error("Ingen fil bifogad", 400)
  if not is_iso_date_shaped(through_date):
    return _error("through_date (ÅÅÅÅ-MM-DD) krävs", 400)
  if note and len(note.encode("utf-16-le", "surrogatepass")) // 2 > attachments.MAX_ATTACHMENT_NOTE_LENGTH:
    return _error("Noteringen är för lång", 400)
  content = await file.read()
  try:
    attachment = await attachments.attach_underlag(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      accountKey,
      {
        "through_date": through_date,
        "note": note,
        "file": {"name": file.filename or "", "type": file.content_type or "", "size": len(content), "buffer": content},
      },
    )
  except attachments.ReconciliationAttachmentError as err:
    return _error(get_error_message(err), 400, code=err.code)
  return _json({"data": {"attachment": attachment}}, 201)


@router.get("/reconciliation/accounts/{accountKey}/attachments/{attachmentId}", summary="The underlag file, inline", response_model=None)
@with_route_context("reconciliation.accounts.attachments.file")
async def attachment_file(ctx: RouteContext, accountKey: str, attachmentId: str) -> Response:
  """Streams the file inline (same shape as /documents/{id}/inline: the company-scoped row authorizes the caller,
  then the non-public bucket is read)."""
  if not is_account_key(accountKey) or not is_uuid(attachmentId):
    return _error("Okänt underlag", 404)
  row = await attachments_store.get_attachment_row(ctx.session, ctx.company_id, accountKey, attachmentId)
  # A row whose key is not in the company's folder of the documents bucket has no file here.
  if not row or not bookkeeping.is_company_folder_object(row["storage_bucket"], row["storage_path"], ctx.company_id):
    return _error("Okänt underlag", 404)
  blob, error = await attachments.download_underlag(row, ctx.company_id)
  if error or blob is None:
    ctx.log.error("underlag download failed", error, {"companyId": str(ctx.company_id), "accountKey": accountKey, "attachmentId": attachmentId})
    return _error("Kunde inte hämta underlaget. Försök igen om en stund.", 500)
  return file_response(
    blob,
    filename=row["file_name"],
    content_type=row["mime_type"],
    disposition="inline",
    cache_control="private, no-store",
    headers={"X-Content-Type-Options": "nosniff"},
  )


class _RemoveBody(ZodModel):
  reason: Annotated[ZString, max_len(500)] | None = OMIT


@router.delete("/reconciliation/accounts/{accountKey}/attachments/{attachmentId}", summary="Stamp underlag removed", response_model=None)
@with_route_context("reconciliation.accounts.attachments.remove", require_write=True)
async def remove_attachment(request: Request, ctx: RouteContext, accountKey: str, attachmentId: str) -> Response:
  """Body { reason? } (an empty body is fine). The file and the row stay (BFL 7 kap.)."""
  if not is_account_key(accountKey) or not is_uuid(attachmentId):
    return _error("Okänt underlag", 404)
  reason: str | None = None
  raw = (await request.body()).decode("utf-8", errors="replace").removeprefix("﻿")
  if raw.strip():
    try:
      parsed = json_parse(raw)
    except (ValueError, RecursionError):
      return _error("Ogiltig JSON", 400)
    body = safe_parse(_RemoveBody, parsed)
    if not body.success or body.data is None:
      return _error("Ogiltig body", 400)
    reason = body.data.reason
  try:
    attachment = await attachments.remove_underlag(ctx.session, ctx.company_id, ctx.user.id, accountKey, attachmentId, reason=reason)
  except attachments.ReconciliationAttachmentError as err:
    return _error(get_error_message(err), 409 if err.code == "ALREADY_REMOVED" else 400, code=err.code)
  if not attachment:
    return _error("Okänt underlag", 404)
  return _json({"data": {"attachment": attachment}})


# ── Bank: mark opening balance ──────────────────────────────────────────────────────────────────────────────────────

# The RPC's English RAISE texts, in the order the TS tested them, and the Swedish sentence each becomes.
_OPENING_BALANCE_MESSAGES: tuple[tuple[str, str], ...] = (
  ("owners and admins", "Endast ägare och administratörer kan markera en ingående balans."),
  ("not found", "Verifikationen kunde inte hittas."),
  ("manual/import", "Bara manuellt eller importerat bokförda verifikationer kan markeras som ingående balans."),
  ("posted entries", "Bara bokförda verifikationer kan markeras som ingående balans."),
  ("bank/cash account", "Verifikationen saknar rad på ett bankkonto (19xx) och kan inte vara en ingående balans."),
  # A mid-year verifikat (a rättelse, a payment) is a movement in the year, never an IB (agent feedback seq 878478).
  (
    "first day of its fiscal period",
    "Bara en verifikation daterad på räkenskapsårets första dag kan markeras som ingående balans. "
    + "En verifikation under året är en händelse i perioden: koppla den mot banken eller rätta den i stället.",
  ),
  (
    "linked bank transactions",
    "Verifikationen är kopplad till en banktransaktion och kan därför inte vara en ingående balans. Ta bort kopplingen först om den är fel.",
  ),
  ("closed fiscal period", "Perioden är stängd. Öppna perioden innan du ändrar verifikationen."),
  ("locked fiscal period", "Perioden är låst. Lås upp perioden innan du ändrar verifikationen."),
)


def opening_balance_error_message(raw: str) -> str:
  """The Swedish sentence for the RPC's error (case-insensitive substring tests, first match wins)."""
  lowered = raw.lower()
  for needle, message in _OPENING_BALANCE_MESSAGES:
    if needle in lowered:
      return message
  return "Kunde inte markera verifikationen som ingående balans."


@router.post("/reconciliation/bank/mark-opening-balance", summary="Mark a bank voucher as the opening balance", response_model=None)
@with_route_context("reconciliation.bank.mark_opening_balance", require_write=True)
async def mark_opening_balance(request: Request, ctx: RouteContext) -> Response:
  """Re-tag a posted manual/import voucher on a bank account as an opening balance (source_type='opening_balance') so
  bank reconciliation stops counting it as a phantom difference. The mark_entry_as_opening_balance RPC enforces the
  owner/admin role, the manual/import precondition, a bank-line check, no bank link, a date on the fiscal year's first
  day and the period lock; its errors become Swedish here."""
  try:
    body = await validate_body(request, MarkOpeningBalanceSchema, log=ctx.log, operation="reconciliation.bank.mark_opening_balance")
  except ValidationFailed as failed:
    return failed.response
  try:
    data = await sie_service.mark_entry_as_opening_balance(ctx.session, ctx.company_id, body.journal_entry_id)
  except PortStub:
    raise
  except Exception as err:
    raw = getattr(err, "message", None)
    return _error(opening_balance_error_message(raw if isinstance(raw, str) else str(err)), 400)
  return _json({"data": data})


# The other route modules register on the same router.
from api.reconciliation import account_endpoints as account_endpoints
from api.reconciliation import bank_endpoints as bank_endpoints
