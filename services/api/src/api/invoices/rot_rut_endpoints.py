# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""ROT/RUT begäran routes (ports of src/app/api/rot-rut/payout-requests/**, invoicing.api.02), registered on the
invoices router and mounted minus /api:

  GET   /rot-rut/eligible                         invoices for the begäran dialog: eligible, blocked, other kinds
  POST  /rot-rut/payout-file                      generate the begäran XML (HUS or grön teknik), record the request, archive the file
  GET   /rot-rut/payout-requests                  request history (all statuses), newest first, with per-invoice items
  PATCH /rot-rut/payout-requests/{id}             advance the begäran lifecycle (submitted, Skatteverkets beslut)
  GET   /rot-rut/payout-requests/{id}/recognition the sale and moms a kontantmetoden payout would book (preview)
  POST  /rot-rut/payout-requests/{id}/settle      book Skatteverkets utbetalning (Debit 19xx / Credit 1513)

"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.api_schemas.invoices import (
  RotRutBeslutFileSchema,
  RotRutLinkVoucherSchema,
  RotRutPayoutFileSchema,
  RotRutReclaimSchema,
  RotRutRequestPatchSchema,
  RotRutSettleSchema,
)
from api.common.errors import error_response, error_response_from_code
from api.common.invariants.iso_date import ISO_DATE_MESSAGE, is_sane_date_string
from api.common.invariants.uuid import is_uuid
from api.common.js_error import UNDEFINED
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.invoices.endpoints import router
from api.invoices.rot_rut_beslut_import import import_rot_rut_beslut_file
from api.invoices.rot_rut_link_voucher import link_rot_rut_payout_voucher, list_rot_rut_payout_voucher_candidates
from api.invoices.rot_rut_receivable import get_payout_ore_rounding
from api.invoices.rot_rut_reclaim import reclaim_rot_rut_refusal
from api.invoices.rot_rut_rules import is_deduction_type
from api.invoices.rot_rut_service import archive_rot_rut_payout_file, create_rot_rut_payout_request, list_gron_teknik_candidates, list_rot_rut_candidates
from api.invoices.rot_rut_settle import settle_rot_rut_payout_request
from api.invoices.rows import select_one
from api.invoices.service import get_payout_recognition

# Forward-only lifecycle: reactivating a cancelled/rejected begäran is impossible from the API (and double-guarded by
# the enforce_rot_rut_request_reactivation trigger); a retry after avslag is a NEW file.
_ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
  "generated": ("submitted", "cancelled"),
  "submitted": ("paid", "partially_paid", "rejected", "cancelled"),
  "paid": (),
  "partially_paid": (),
  "rejected": (),
  "cancelled": (),
}


def _json(data: Any) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data))


@router.get("/rot-rut/eligible", summary="Invoices for a ROT/RUT payout request", response_model=None)
@with_route_context("rot_rut.eligible")
async def list_eligible_invoices(request: Request, ctx: RouteContext) -> Response:
  """`?type=rot|rut|gron_teknik` (a missing or unknown type reads as rot). Every deduction-carrying invoice is in
  `eligible` (with the amounts the request will use) or `blocked` (with the exact blocker, the same evaluation as the
  file generator), or counted in `other_type_counts` when its deduction goes in another kind of file and e-tjänst.
  Grön teknik lists invoices for the grön teknik Begaran file, uploaded in Skatteverkets e-tjänst Grön teknik: företag."""
  type_param = request.query_params.get("type")
  type_ = "rut" if type_param == "rut" else "gron_teknik" if type_param == "gron_teknik" else "rot"

  result = (
    await list_gron_teknik_candidates(ctx.session, ctx.company_id)
    if type_ == "gron_teknik"
    else await list_rot_rut_candidates(ctx.session, ctx.company_id, type_)
  )
  if not result["ok"]:
    ctx.log.error("failed to list rot/rut candidates", error=repr(result["dbError"]))
    return error_response(result["dbError"], ctx.log, request_id=ctx.request_id)

  return _json({"data": {"type": type_, "eligible": result["eligible"], "blocked": result["blocked"], "other_type_counts": result["other_type_counts"]}})


@router.post("/rot-rut/payout-file", summary="Generate a ROT/RUT payout request file", response_model=None)
@with_route_context("rot_rut.payout_file", require_write=True)
async def create_payout_file(request: Request, ctx: RouteContext) -> Response:
  """The begäran-om-utbetalning XML for the selected invoices: the HUS file (schema V6) for rot and rut, the grön teknik
  Begaran file for gron_teknik. An invoice of another kind than the file's is blocked, never moved. All-or-nothing: any
  ineligible invoice rejects the request with per-invoice blockers. The begäran is recorded (one active begäran per
  invoice, DB-enforced) and the file archived as räkenskapsinformation, best-effort. The XML is returned inline (it embeds
  the buyers' personnummer, as the schema requires): it only exists to be uploaded by hand on skatteverket.se."""
  try:
    input_ = zod_output(await validate_body(request, RotRutPayoutFileSchema))
  except ValidationFailed as failed:
    return failed.response

  result = await create_rot_rut_payout_request(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    {"type": input_["deduction_type"], "invoiceIds": input_["invoice_ids"], "name": input_.get("name")},
  )
  if not result["ok"]:
    details: dict[str, Any] = {}
    if result.get("blockers"):
      details["blockers"] = result["blockers"]
    if result.get("missingInvoiceIds"):
      details["missing_invoice_ids"] = result["missingInvoiceIds"]
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id, details=details)

  file = result["file"]
  # Archive the XML as räkenskapsinformation (7-year retention). Best-effort: the user gets the file either way and can
  # re-generate; a failed archive must not orphan the begäran.
  file_document_id: str | None = None
  try:
    archived = await archive_rot_rut_payout_file(ctx.session, ctx.user.id, ctx.company_id, result["request"]["id"], file)
    file_document_id = archived.document_id
  except Exception as doc_error:
    ctx.log.error("failed to archive rot/rut payout file document", error=repr(doc_error))

  ctx.log.info(
    "rot/rut payout file generated",
    requestId=result["request"]["id"],
    type=input_["deduction_type"],
    arenden=len(file["arenden"]),
    requestedTotal=file["requested_total"],
  )
  return _json(
    {
      "data": {
        "request": {**result["request"], "file_document_id": file_document_id},
        "xml": file["xml"],
        "file_name": file["file_name"],
        "arenden": file["arenden"],
        "warnings": file["warnings"],
      }
    }
  )


@router.get("/rot-rut/payout-requests", summary="ROT/RUT payout request history", response_model=None)
@with_route_context("rot_rut.requests.list")
async def list_payout_requests(request: Request, ctx: RouteContext) -> Response:
  # Explicit projections: identifiers and amounts, never customer ids through the invoice join.
  type_filter = request.query_params.get("type")
  type_clause = ""
  values: dict[str, Any] = {"c": str(ctx.company_id)}
  # Any deduction kind filters: rot and rut (HUS file), gron_teknik (its own Begaran file).
  if is_deduction_type(type_filter):
    type_clause = " AND r.deduction_type = :t"
    values["t"] = type_filter
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text(f"""
              SELECT r.id, r.name, r.deduction_type, r.status, r.requested_total, r.decided_total, r.file_name, r.file_document_id,
                     r.created_at, r.submitted_at, r.decided_at, r.settlement_journal_entry_id, r.reclaim_journal_entry_id,
                     r.reclaimed_at, r.skv_referensnummer,
                     COALESCE((
                       SELECT json_agg(json_build_object(
                         'id', it.id, 'invoice_id', it.invoice_id, 'requested_amount', it.requested_amount,
                         'decided_amount', it.decided_amount, 'reclaimed_amount', it.reclaimed_amount,
                         'invoice', (SELECT json_build_object('id', i.id, 'invoice_number', i.invoice_number, 'status', i.status,
                                                              'remaining_amount', i.remaining_amount)
                                       FROM invoices i WHERE i.id = it.invoice_id)
                       ) ORDER BY it.created_at, it.id)
                       FROM rot_rut_payout_request_items it WHERE it.request_id = r.id
                     ), '[]'::json) AS items
                FROM rot_rut_payout_requests r
               WHERE r.company_id = CAST(:c AS uuid){type_clause}
               ORDER BY r.created_at DESC, r.id
               LIMIT 100
            """),
            values,
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    ctx.log.error("failed to list rot/rut payout requests", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": [pg_row(r) for r in rows]})


@router.patch("/rot-rut/payout-requests/{request_id}", summary="Advance a ROT/RUT payout request", response_model=None)
@with_route_context("rot_rut.requests.patch", require_write=True)
async def patch_payout_request(request: Request, ctx: RouteContext, request_id: str) -> Response:
  """Mark the file as uploaded (submitted), or record Skatteverkets beslut (paid / partially_paid / rejected +
  decided_total). Booking the actual payout is POST {id}/settle."""
  try:
    input_ = zod_output(await validate_body(request, RotRutRequestPatchSchema))
  except ValidationFailed as failed:
    return failed.response

  try:
    async with ctx.session.begin_nested():
      payout_request = await select_one(
        ctx.session,
        "SELECT * FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:id AS text) AS uuid)",
        {"c": str(ctx.company_id), "id": request_id},
      )
  except DBAPIError as e:
    ctx.log.error("failed to fetch rot/rut payout request", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if payout_request is None:
    return error_response_from_code("ROT_RUT_REQUEST_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  status_from = payout_request["status"]
  status_to = input_["status"]
  if status_to not in _ALLOWED_TRANSITIONS.get(status_from, ()):
    return error_response_from_code("ROT_RUT_INVALID_STATUS_TRANSITION", ctx.log, request_id=ctx.request_id, details={"from": status_from, "to": status_to})
  # Partial approval without the approved amount is meaningless.
  if status_to == "partially_paid" and "decided_total" not in input_:
    return error_response_from_code(
      "ROT_RUT_INVALID_STATUS_TRANSITION",
      ctx.log,
      request_id=ctx.request_id,
      details={"from": status_from, "to": status_to, "reason": "decided_total krävs för delvis beviljad"},
    )

  now = datetime.now(UTC)
  update: dict[str, Any] = {"status": status_to}
  if status_to == "submitted":
    update["submitted_at"] = now
  if status_to in ("paid", "partially_paid", "rejected"):
    update["decided_at"] = now
    update["decided_total"] = input_["decided_total"] if "decided_total" in input_ else (payout_request["requested_total"] if status_to == "paid" else 0)

  assignments = ", ".join(f"{k} = :{k}" for k in update)
  try:
    async with ctx.session.begin_nested():
      updated = (
        (
          await ctx.session.execute(
            text(f"""
              UPDATE rot_rut_payout_requests SET {assignments} WHERE company_id = CAST(:_c AS uuid) AND id = CAST(:_id AS uuid)
              RETURNING id, name, deduction_type, status, requested_total, decided_total, submitted_at, decided_at, settlement_journal_entry_id
            """),
            {**update, "_c": str(ctx.company_id), "_id": request_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    ctx.log.error("failed to update rot/rut payout request", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if updated is None:
    # .single() over zero rows is PostgREST's PGRST116, which errorResponse answered.
    no_row = {"code": "PGRST116", "message": "Cannot coerce the result to a single JSON object", "details": "The result contains 0 rows"}
    ctx.log.error("failed to update rot/rut payout request", error=repr(no_row))
    return error_response(no_row, ctx.log, request_id=ctx.request_id)

  # Status transitions record Skatteverkets beslut: the audit trail shows who recorded them.
  ctx.log.info(
    "rot/rut payout request status changed",
    userId=str(ctx.user.id),
    payoutRequestId=request_id,
    **{"from": status_from, "to": status_to},
    decidedTotal=update.get("decided_total"),
  )

  # Full approval: mirror the per-invoice godkänt belopp onto the items. Partial approval leaves them null: the split
  # is only known from Skatteverkets beslut, never guessed.
  if status_to == "paid" and "decided_total" not in input_:
    try:
      async with ctx.session.begin_nested():
        items = (
          await ctx.session.execute(
            text("SELECT id, requested_amount FROM rot_rut_payout_request_items WHERE request_id = CAST(:id AS uuid)"), {"id": request_id}
          )
        ).all()
    except DBAPIError as e:
      ctx.log.warning("failed to fetch items for decided_amount mirror", requestId=request_id, message=pg_error_message(e))
    else:
      for item in items:
        try:
          async with ctx.session.begin_nested():
            await ctx.session.execute(
              text("UPDATE rot_rut_payout_request_items SET decided_amount = :a WHERE id = :id"), {"a": item.requested_amount, "id": item.id}
            )
        except DBAPIError as e:
          ctx.log.warning("failed to mirror decided_amount onto item", itemId=str(item.id), message=pg_error_message(e))

  return _json({"data": pg_row(updated)})


@router.post("/rot-rut/payout-requests/{request_id}/settle", summary="Book Skatteverket's ROT/RUT payout", response_model=None)
@with_route_context("rot_rut.requests.settle", require_write=True)
async def settle_payout_request(request: Request, ctx: RouteContext, request_id: str) -> Response:
  """Books Skatteverkets utbetalning for a begäran: Debit 19xx / Credit 1513. The amount defaults to
  decided_total, falling back to requested_total; the requested total completes the begäran as paid, less records
  partially_paid. Headless: no bank transaction is linked (the transactions inbox settles WITH the bank row). The
  journal entry is the accounting record, so an engine failure blocks the operation."""
  try:
    input_ = zod_output(await validate_body(request, RotRutSettleSchema))
  except ValidationFailed as failed:
    return failed.response

  outcome = await settle_rot_rut_payout_request(
    ctx.session,
    ctx.user.id,
    ctx.company_id,
    {"requestId": request_id, "paymentDate": input_["payment_date"], "amount": input_.get("amount"), "bankAccount": input_.get("bank_account")},
  )
  if not outcome["ok"]:
    if outcome["kind"] == "code":
      details = jsonable_encoder(outcome["details"]) if "details" in outcome else UNDEFINED
      return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id, details=details)
    if outcome["stage"] == "fetch":
      ctx.log.error("failed to fetch rot/rut payout request", error=repr(outcome["error"]))
    elif outcome["stage"] == "book":
      ctx.log.error("failed to book rot/rut payout entry", error=repr(outcome["error"]))
    # At stage 'update' the voucher is posted: name it so nobody books the payout twice while repairing the request.
    if outcome.get("journalEntryId"):
      return error_response(outcome["error"], ctx.log, request_id=ctx.request_id, details={"journal_entry_id": outcome["journalEntryId"]})
    return error_response(outcome["error"], ctx.log, request_id=ctx.request_id)

  ctx.log.info(
    "rot/rut payout settled",
    userId=str(ctx.user.id),
    payoutRequestId=request_id,
    journalEntryId=outcome["journalEntryId"],
    amount=outcome["amount"],
    fullyPaid=outcome["fullyPaid"],
  )
  return _json({"data": {"request": outcome["request"], "journal_entry_id": outcome["journalEntryId"]}})


@router.get("/rot-rut/payout-requests/{request_id}/link-voucher", summary="Verifikat a ROT/RUT payout request could be linked to", response_model=None)
@with_route_context("rot_rut.requests.link_voucher_candidates")
async def list_link_voucher_candidates(ctx: RouteContext, request_id: str) -> Response:
  """Posted, unreversed verifikat crediting 1513, dated on or after the begäran was created, not already settling
  another begäran. Under kontantmetoden also a payout booked by hand the two-step way (revenue and moms instead of 1513)
  whose money in is exactly the begäran's expected payout."""
  try:
    async with ctx.session.begin_nested():
      payout_request = await select_one(
        ctx.session,
        "SELECT id, created_at, requested_total, decided_total FROM rot_rut_payout_requests "
        + "WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:id AS text) AS uuid)",
        {"c": str(ctx.company_id), "id": request_id},
      )
      settings = await select_one(ctx.session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)})
  except DBAPIError as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if payout_request is None:
    return error_response_from_code("ROT_RUT_REQUEST_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  expected = payout_request["decided_total"] if payout_request["decided_total"] is not None else payout_request["requested_total"]
  two_step_amount = expected if settings and settings["accounting_method"] == "cash" else None
  try:
    async with ctx.session.begin_nested():
      data = await list_rot_rut_payout_voucher_candidates(ctx.session, ctx.company_id, str(payout_request["created_at"])[:10], two_step_amount=two_step_amount)
  except DBAPIError as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": data})


def _finite_decimal(value: str) -> Decimal | None:
  try:
    parsed = Decimal(value)
  except InvalidOperation:
    return None
  return parsed if parsed.is_finite() else None


async def _requested_total(ctx: RouteContext, request_id: str) -> dict[str, Any] | None:
  """The active company's begäran as the payout previews read it (id, requested_total); None when it has none by that id."""
  if not is_uuid(request_id):
    return None
  return await select_one(
    ctx.session,
    "SELECT id, requested_total FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid) AND id = CAST(CAST(:id AS text) AS uuid)",
    {"c": str(ctx.company_id), "id": request_id},
  )


@router.get("/rot-rut/payout-requests/{request_id}/ore-rounding", summary="The öre rounding a ROT/RUT payout would book", response_model=None)
@with_route_context("rot_rut.requests.ore_rounding")
async def payout_ore_rounding(ctx: RouteContext, request_id: str, paid_amount: str) -> Response:
  """Fortknox-only read (invoicing gate): getPayoutOreRounding, which RotRutPayoutMatchDialog ran over supabase-js to
  preview the öresavrundning of a payout settling a begäran in full ({rounding, invoiceCount}). The begäran's
  requested_total is read here, scoped to the active company."""
  paid = _finite_decimal(paid_amount)
  if paid is None:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": {"paid_amount": ["Expected number"]}})
  try:
    async with ctx.session.begin_nested():
      payout_request = await _requested_total(ctx, request_id)
      if payout_request is None:
        return error_response_from_code("ROT_RUT_REQUEST_NOT_FOUND", ctx.log, request_id=ctx.request_id)
      data = await get_payout_ore_rounding(ctx.session, ctx.company_id, payout_request, paid)
  except DBAPIError as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": data})


@router.get("/rot-rut/payout-requests/{request_id}/recognition", summary="The sale and VAT a ROT/RUT payout would book", response_model=None)
@with_route_context("rot_rut.requests.recognition")
async def payout_recognition(ctx: RouteContext, request_id: str, paid_amount: str, payment_date: str) -> Response:
  """Fortknox-only read (invoicing.api.26): getPayoutRecognition, which RotRutPayoutMatchDialog ran over supabase-js to
  preview the försäljning and moms a kontantmetoden payout books instead of 1513 ({recognition: {amount, lines, invoices} |
  null}). A split per invoice that is unknown answers the settle's own ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN."""
  paid = _finite_decimal(paid_amount)
  fields: dict[str, list[str]] = {}
  if paid is None:
    fields["paid_amount"] = ["Expected number"]
  if not is_sane_date_string(payment_date):
    fields["payment_date"] = [ISO_DATE_MESSAGE]
  if fields:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"fields": fields})
  try:
    async with ctx.session.begin_nested():
      payout_request = await _requested_total(ctx, request_id)
  except DBAPIError as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if payout_request is None:
    return error_response_from_code("ROT_RUT_REQUEST_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  result = await get_payout_recognition(ctx.session, ctx.company_id, payout_request, paid, payment_date)
  if result["ok"]:
    return _json({"data": {"recognition": result["recognition"]}})
  if "code" in result:
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id, details=result["details"])
  return error_response(result["error"], ctx.log, request_id=ctx.request_id)


@router.post("/rot-rut/payout-requests/{request_id}/link-voucher", summary="Link a ROT/RUT payout request to an existing verifikat", response_model=None)
@with_route_context("rot_rut.requests.link_voucher", require_write=True)
async def link_voucher(request: Request, ctx: RouteContext, request_id: str) -> Response:
  """Links the begäran (and any request_ids the same transfer paid) to a payout verifikat that already exists. Books
  nothing; dry_run checks without writing."""
  try:
    input_ = zod_output(await validate_body(request, RotRutLinkVoucherSchema))
  except ValidationFailed as failed:
    return failed.response

  outcome = await link_rot_rut_payout_voucher(
    ctx.session,
    ctx.company_id,
    request_ids=list(dict.fromkeys([request_id, *(input_.get("request_ids") or [])])),
    journal_entry_id=input_["journal_entry_id"],
    dry_run=input_.get("dry_run", False),
  )
  if not outcome["ok"]:
    if outcome["kind"] == "code":
      details = jsonable_encoder(outcome["details"]) if "details" in outcome else UNDEFINED
      return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id, details=details)
    ctx.log.error("rot/rut payout voucher link failed", error=repr(outcome["error"]))
    return error_response(outcome["error"], ctx.log, request_id=ctx.request_id)

  result = outcome["result"]
  if not result["dry_run"]:
    ctx.log.info(
      "rot/rut payout voucher linked",
      userId=str(ctx.user.id),
      payoutRequestId=request_id,
      journalEntryId=input_["journal_entry_id"],
      alreadyLinked=result["already_linked"],
    )
  return _json({"data": result})


@router.post("/rot-rut/payout-requests/{request_id}/reclaim", summary="Book a refused ROT/RUT share back onto the customer", response_model=None)
@with_route_context("rot_rut.requests.reclaim", require_write=True)
async def reclaim_refused_share(request: Request, ctx: RouteContext, request_id: str) -> Response:
  """Books the share of a begäran that Skatteverket refused back onto the customer(s) and reopens their invoices:
  Debit 1510 / Credit 1513 per invoice. The amounts come from the recorded beslut; the body carries only the date."""
  try:
    input_ = zod_output(await validate_body(request, RotRutReclaimSchema))
  except ValidationFailed as failed:
    return failed.response

  outcome = await reclaim_rot_rut_refusal(ctx.session, ctx.user.id, ctx.company_id, request_id=request_id, booking_date=input_["booking_date"])
  if not outcome["ok"]:
    if outcome["kind"] == "code":
      details = jsonable_encoder(outcome["details"]) if "details" in outcome else UNDEFINED
      return error_response_from_code(outcome["code"], ctx.log, request_id=ctx.request_id, details=details)
    if outcome["stage"] == "book":
      ctx.log.error("failed to book rot/rut reclaim entry", error=repr(outcome["error"]))
    else:
      ctx.log.error("rot/rut reclaim failed", error=repr(outcome["error"]), stage=outcome["stage"])
    return error_response(outcome["error"], ctx.log, request_id=ctx.request_id)

  ctx.log.info(
    "rot/rut refused share reclaimed",
    userId=str(ctx.user.id),
    payoutRequestId=request_id,
    journalEntryId=outcome["journal_entry_id"],
    reclaimedTotal=str(outcome["reclaimed_total"]),
  )
  return _json({"data": {"journal_entry_id": outcome["journal_entry_id"], "reclaimed_total": outcome["reclaimed_total"], "invoices": outcome["invoices"]}})


@router.post("/rot-rut/beslut/import", summary="Import Skatteverkets ROT/RUT beslutsfil", response_model=None)
@with_route_context("rot_rut.beslut.import", require_write=True)
async def import_beslut(request: Request, ctx: RouteContext) -> Response:
  """Record godkänt belopp from the beslutsfil on the matching payout requests. Matching is exact-only and each beslut
  applies all-or-nothing; unmatched beslut are reported per entry. Booking the payout stays with settle."""
  try:
    file = zod_output(await validate_body(request, RotRutBeslutFileSchema))
  except ValidationFailed as failed:
    return failed.response

  result = await import_rot_rut_beslut_file(ctx.session, ctx.company_id, file)
  if not result["ok"]:
    return error_response_from_code(result["code"], ctx.log, request_id=ctx.request_id)

  ctx.log.info("rot/rut beslutsfil imported", imported=result["imported"], alreadyImported=result["already_imported"], errors=result["errors"])
  return _json({"data": result})
