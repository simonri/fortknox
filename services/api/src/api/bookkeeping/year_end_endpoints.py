"""The year-end routes under /bookkeeping/fiscal-periods/{period_id} (ports of src/app/api/bookkeeping/fiscal-periods/
[id]/{arsredovisning/**,bokslut-checklist,bokslut-readiness,depreciation,accruals,bokslutsdispositioner}/route.ts,
bookkeeping.api.01).

The routes are bookkeeping's; the services behind them are the closing module's (api.closing.service), the income
statement is reports', and the verifikat go through the bookkeeping engine. Until those land they are stubs.
"""

import re
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import service as closing
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.file_response import file_response
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZCoerceNumber,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  gt,
  gte,
  lte,
  max_len,
  min_len,
  regex,
  safe_parse,
  uuid,
  zod_output,
  zod_refine,
)
from api.companies import context as company_context
from api.companies.entity_type import resolve_company_entity_type, supports_corporate_tax_dispositions
from api.dimensions.service import DimensionsBagSchema
from api.logging import Logger
from api.money import js_math_round, round_ore, to_double
from api.reports import service as reports

_P = "/bookkeeping/fiscal-periods/{period_id}"


def _ctx(ctx: RouteContext, log: Logger | None = None) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log or ctx.log)


def _door(outcome: Any, log: Logger, request_id: str) -> Response:
  return operations.session_failure_response(outcome, log, request_id)


def _not_found(err: BaseException) -> bool:
  return bool(re.search(r"not found", str(err), re.I))


def _search_param(request: Request, name: str) -> str | None:
  """URLSearchParams.get: the first value of a repeated key."""
  values = request.query_params.getlist(name)
  return values[0] if values else None


async def _period(ctx: RouteContext, period_id: str, columns: str) -> dict[str, Any] | None:
  """`.from('fiscal_periods').select(columns).eq('id').eq('company_id')` as `.single()`/`.maybeSingle()`: None when no
  row (or an id that is not a uuid)."""
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text(f"SELECT {columns} FROM fiscal_periods WHERE id = CAST(:id AS text)::uuid AND company_id = :c"), {"id": period_id, "c": ctx.company_id}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return None
  return pg_row(rows[0]) if len(rows) == 1 else None


# ── Årsredovisning ───────────────────────────────────────────────────────────────────────────────────────────


@router.get(f"{_P}/arsredovisning", summary="The annual report draft with its compliance state", response_model=None)
@with_route_context("period.arsredovisning_data", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_data(ctx: RouteContext, period_id: str) -> Response:
  try:
    model = await closing.build_canonical_annual_report(ctx.session, ctx.company_id, period_id, stage="draft", include_ixbrl=False)
    return JSONResponse(
      {
        "data": model["report"],
        "compliance": {
          "profile": model["profile"],
          "disclosures": model["disclosures"],
          "eligibility": model["eligibility"],
          "validation": model["validation"],
          "capabilities": closing.get_annual_report_capabilities(model["entity_type"], model["report"]["accounting_framework"], model["eligibility"]),
        },
      }
    )
  except Exception as err:
    if _not_found(err):
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.get(f"{_P}/arsredovisning/compliance", summary="The annual report compliance state", response_model=None)
@with_route_context("period.arsredovisning_compliance_get", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_compliance_get(ctx: RouteContext, period_id: str) -> Response:
  try:
    model = await closing.build_canonical_annual_report(ctx.session, ctx.company_id, period_id, stage="draft", include_ixbrl=False)
    return JSONResponse({"data": closing.compliance_response_data(model)})
  except Exception as err:
    # The builder applies the company filter and raises 'Fiscal period not found' for missing/foreign periods.
    if _not_found(err):
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return error_response(err, ctx.log, request_id=ctx.request_id)


async def _workflow(ctx: RouteContext, request: Request | None, schema: Any, call: Any, *, created: bool = False) -> Response:
  """validateBody, then the workflow-service operation through the session door."""
  body: Any = None
  if request is not None:
    try:
      body = await validate_body(request, schema)
    except ValidationFailed as e:
      return e.response
  outcome = await call(body)
  if not outcome.ok:
    return _door(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data}, status_code=201 if created else 200)


@router.patch(f"{_P}/arsredovisning/compliance", summary="Save annual report compliance facts", response_model=None)
@with_route_context("period.arsredovisning_compliance_patch", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_compliance_patch(request: Request, ctx: RouteContext, period_id: str) -> Response:
  return await _workflow(
    ctx, request, closing.compliance_update_schema(), lambda body: closing.update_arsredovisning_compliance(_ctx(ctx), period_id, body, dry_run=False)
  )


@router.get(f"{_P}/arsredovisning/ixbrl", summary="The iXBRL annual report", response_model=None)
@with_route_context(
  "period.arsredovisning_ixbrl", require_complete_ledger=lambda request: not _search_param(request, "version"), uuid_params={"period_id": "PERIOD_NOT_FOUND"}
)
async def arsredovisning_ixbrl(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """The document IS the presentation: the wizard renders it in an iframe, `?download=1` exports the same bytes.
  `utdelning=N` is the proposed dividend in whole SEK for the resultatdisposition."""
  download = _search_param(request, "download") == "1"
  version_id = _search_param(request, "version") or None
  utdelning_raw = _search_param(request, "utdelning")
  input_: dict[str, Any] = {"fiscal_period_id": period_id, "version_id": version_id, "proposed_dividend": _js_number(utdelning_raw) if utdelning_raw else None}
  # require_complete_ledger already holds the SIE read lease for a live read.
  outcome = await closing.get_arsredovisning_ixbrl_file(_ctx(ctx), input_, lease_live_read=False)
  if not outcome.ok:
    return _door(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _door(OperationOutcome(ok=False, code="INTERNAL_ERROR"), ctx.log, ctx.request_id)
  file = outcome.data
  headers = {
    "Pragma": "no-cache",
    # Generation warnings surfaced without disturbing the body.
    "X-Ixbrl-Warning-Count": str(file.get("warningCount") or 0),
  }
  if file.get("versionId"):
    headers["X-Annual-Report-Version"] = file["versionId"]
  return file_response(
    bytes(file["bytes"]),
    filename=file["filename"],
    # Served as XHTML so iframe preview renders the inline XBRL document exactly as Bolagsverket will present it.
    content_type=file["contentType"],
    disposition="attachment" if download else "inline",
    cache_control="private, no-store, no-cache, must-revalidate",
    headers=headers,
  )


def _js_number(raw: str) -> float:
  """Number(raw)."""
  from api.common.js_json import js_to_number

  return js_to_number(raw)


@router.get(f"{_P}/arsredovisning/ixbrl/validate", summary="Validate the iXBRL annual report", response_model=None)
@with_route_context("period.arsredovisning_ixbrl_validate", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_ixbrl_validate(request: Request, ctx: RouteContext, period_id: str) -> Response:
  version_id = _search_param(request, "version") or None
  utdelning_raw = _search_param(request, "utdelning")
  outcome = await closing.validate_arsredovisning_ixbrl(
    _ctx(ctx), {"fiscal_period_id": period_id, "version_id": version_id, "proposed_dividend": _js_number(utdelning_raw) if utdelning_raw else None}
  )
  if not outcome.ok:
    return _door(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return JSONResponse({"data": outcome.preview})
  return JSONResponse({"data": outcome.data})


@router.get(f"{_P}/arsredovisning/narrative", summary="The annual report narrative", response_model=None)
@with_route_context("period.arsredovisning_narrative_get", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_narrative_get(ctx: RouteContext, period_id: str) -> Response:
  try:
    # The POST handler's period-ownership pre-check, so company A cannot probe company B's period ids.
    if await _period(ctx, period_id, "id") is None:
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return JSONResponse({"data": await closing.get_narrative(ctx.session, ctx.company_id, period_id)})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post(f"{_P}/arsredovisning/narrative", summary="Save the annual report narrative", response_model=None)
@with_route_context("period.arsredovisning_narrative_post", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_narrative_post(request: Request, ctx: RouteContext, period_id: str) -> Response:
  """Deliberately NOT gated on the bookkeeping period lock: the normal flow closes the period before the
  årsredovisning is written."""
  return await _workflow(
    ctx, request, closing.narrative_update_schema(), lambda body: closing.update_arsredovisning_narrative(_ctx(ctx), period_id, body, dry_run=False)
  )


@router.get(f"{_P}/arsredovisning/pdf", summary="The annual report PDF", response_model=None)
@with_route_context(
  "period.arsredovisning_pdf", require_complete_ledger=lambda request: not _search_param(request, "version"), uuid_params={"period_id": "PERIOD_NOT_FOUND"}
)
async def arsredovisning_pdf(request: Request, ctx: RouteContext, period_id: str) -> Response:
  version_id = _search_param(request, "version") or None
  outcome = await closing.get_arsredovisning_pdf_file(_ctx(ctx), {"fiscal_period_id": period_id, "version_id": version_id}, lease_live_read=False)
  if not outcome.ok:
    return _door(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _door(OperationOutcome(ok=False, code="INTERNAL_ERROR"), ctx.log, ctx.request_id)
  file = outcome.data
  headers = {"Pragma": "no-cache"}
  if file.get("versionId"):
    headers["X-Annual-Report-Version"] = file["versionId"]
  return file_response(
    bytes(file["bytes"]),
    filename=file["filename"],
    content_type=file["contentType"],
    disposition="inline",
    # The ÅR carries company financials and officer names: no intermediary may cache it.
    cache_control="private, no-store, no-cache, must-revalidate",
    headers=headers,
  )


@router.patch(f"{_P}/arsredovisning/signatures/{{signature_id}}", summary="Record or decline a signature", response_model=None)
@with_route_context("period.arsredovisning_signature_patch", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND", "signature_id": "NOT_FOUND"})
async def arsredovisning_signature_patch(request: Request, ctx: RouteContext, period_id: str, signature_id: str) -> Response:
  return await _workflow(
    ctx,
    request,
    closing.signature_transition_schema(),
    lambda body: closing.record_arsredovisning_signature(_ctx(ctx), period_id, signature_id, body, dry_run=False),
  )


@router.delete(f"{_P}/arsredovisning/signatures/{{signature_id}}", summary="Remove an unbound pending signer", response_model=None)
@with_route_context("period.arsredovisning_signature_delete", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND", "signature_id": "NOT_FOUND"})
async def arsredovisning_signature_delete(ctx: RouteContext, period_id: str, signature_id: str) -> Response:
  outcome = await closing.remove_arsredovisning_signatory(_ctx(ctx), period_id, signature_id, dry_run=False)
  if not outcome.ok:
    return _door(outcome, ctx.log, ctx.request_id)
  return Response(status_code=204)


@router.get(f"{_P}/arsredovisning/signatures", summary="The annual report signer roster", response_model=None)
@with_route_context("period.arsredovisning_signatures_list", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_signatures_list(ctx: RouteContext, period_id: str) -> Response:
  try:
    return JSONResponse({"data": await closing.list_signature_requests(ctx.session, ctx.company_id, period_id)})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post(f"{_P}/arsredovisning/signatures", summary="Add a signer to the roster", response_model=None)
@with_route_context("period.arsredovisning_signatures_create", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def arsredovisning_signatures_create(request: Request, ctx: RouteContext, period_id: str) -> Response:
  return await _workflow(
    ctx, request, closing.signatory_create_schema(), lambda body: closing.add_arsredovisning_signatory(_ctx(ctx), period_id, body, dry_run=False)
  )


@router.get(f"{_P}/arsredovisning/versions", summary="The frozen annual report versions", response_model=None)
@with_route_context("period.arsredovisning_versions_list")
async def arsredovisning_versions_list(ctx: RouteContext, period_id: str) -> Response:
  try:
    if await _period(ctx, period_id, "id") is None:
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return JSONResponse({"data": await closing.list_annual_report_versions(ctx.session, ctx.company_id, period_id)})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.post(f"{_P}/arsredovisning/versions", summary="Freeze an annual report version", response_model=None)
@with_route_context("period.arsredovisning_versions_create", require_write=True)
async def arsredovisning_versions_create(request: Request, ctx: RouteContext, period_id: str) -> Response:
  return await _workflow(
    ctx,
    request,
    closing.version_create_schema(),
    lambda body: closing.create_arsredovisning_version(_ctx(ctx), period_id, body, dry_run=False),
    created=True,
  )


# ── Bokslut checklist and readiness ──────────────────────────────────────────────────────────────────────────


@router.get(f"{_P}/bokslut-checklist", summary="The bokslut checklist", response_model=None)
@with_route_context("period.bokslut_checklist", uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def bokslut_checklist(ctx: RouteContext, period_id: str) -> Response:
  checklist = await closing.build_bokslut_checklist(ctx.session, ctx.company_id, ctx.user.id, period_id)
  if not checklist:
    return error_response_from_code("PERIOD_NOT_FOUND", ctx.log.bind(periodId=period_id), request_id=ctx.request_id)
  return JSONResponse({"data": checklist})


class ChecklistPatchSchema(ZodModel):
  item_key: Annotated[ZString, regex(r"^[a-z0-9_]{1,64}$")]
  state: Literal["open", "done", "not_applicable"]
  note: Annotated[ZString, max_len(2000)] | None = OMIT


@router.patch(f"{_P}/bokslut-checklist", summary="Tick one bokslut checklist item", response_model=None)
@with_route_context("period.bokslut_checklist.set", require_write=True, uuid_params={"period_id": "PERIOD_NOT_FOUND"})
async def bokslut_checklist_set(request: Request, ctx: RouteContext, period_id: str) -> Response:
  try:
    body = json_parse(await request.body())
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Ogiltig JSON"}, status_code=400)
  parsed = safe_parse(ChecklistPatchSchema, body)
  if not parsed.success or parsed.data is None:
    return JSONResponse({"error": "Ogiltig body: item_key och state (open/done/not_applicable) krävs"}, status_code=400)
  # The period must be this company's before anything is written.
  existing = await closing.build_bokslut_checklist(ctx.session, ctx.company_id, ctx.user.id, period_id, readiness=None)
  if not existing:
    return error_response_from_code("PERIOD_NOT_FOUND", ctx.log.bind(periodId=period_id), request_id=ctx.request_id)
  try:
    await closing.set_checklist_item(
      ctx.session, ctx.company_id, ctx.user.id, period_id, {"item_key": parsed.data.item_key, "state": parsed.data.state, "note": parsed.data.note}
    )
  except closing.BokslutChecklistError as err:
    return JSONResponse({"error": get_error_message(err), "code": err.code}, status_code=400)
  checklist = await closing.build_bokslut_checklist(ctx.session, ctx.company_id, ctx.user.id, period_id)
  return JSONResponse({"data": checklist})


@router.get(f"{_P}/bokslut-readiness", summary="The aggregated bokslut readiness report", response_model=None)
@with_route_context("period.bokslut_readiness")
async def bokslut_readiness(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    report = await closing.build_bokslut_readiness_report(ctx.session, ctx.company_id, ctx.user.id, period_id)
    return JSONResponse({"data": report})
  except Exception as err:
    # The period is not one of the active company's (a tab left open after switching company, a period removed since):
    # a 404 the page shows as its message, logged by error_response_from_code at warn. Not an aggregation failure, so
    # nothing at error level.
    if getattr(err, "code", None) == "PERIOD_NOT_FOUND":
      return error_response_from_code("PERIOD_NOT_FOUND", op_log, request_id=ctx.request_id)
    op_log.error("bokslut readiness aggregation failed", error=repr(err))
    return error_response_from_code("YEAR_END_PREVIEW_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(err)})


# ── Depreciation ─────────────────────────────────────────────────────────────────────────────────────────────


class DepreciationCommitSchema(ZodModel):
  # Optional whitelist: only these assets are posted; empty / omitted posts all proposed depreciations.
  asset_ids: list[Annotated[ZString, uuid()]] = OMIT


class TaxElectionSchema(ZodModel):
  method: Literal["rakenskapsenlig", "restvarde"]
  selected_rule: Literal["huvudregel_30", "kompletteringsregel_20"] = OMIT
  opening_tax_value: Annotated[ZMoney, gte(0)] = OMIT
  elected_deduction: Annotated[ZMoney, gte(0)]
  book_conformity_confirmed: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "TaxElectionSchema":
    ctx = RefineCtx()
    if self.method == "rakenskapsenlig" and not self.selected_rule:
      ctx.add("Välj 30-procentsregeln eller 20-procentsregeln.", ["selected_rule"])
    if self.method == "restvarde" and self.selected_rule:
      ctx.add("Restvärdeavskrivning har ingen kompletteringsregel.", ["selected_rule"])
    if self.method == "rakenskapsenlig" and self.book_conformity_confirmed is not True:
      ctx.add("Bekräfta att avdraget motsvarar bokslutets totala avskrivning.", ["book_conformity_confirmed"])
    ctx.done()
    return self


class TaxPreviewQuerySchema(ZodModel):
  tax_method: Literal["rakenskapsenlig", "restvarde"] = OMIT
  tax_rule: Literal["huvudregel_30", "kompletteringsregel_20"] = OMIT
  opening_tax_value: Annotated[ZCoerceNumber, gte(0)] = OMIT

  @zod_refine
  def _refine(self) -> "TaxPreviewQuerySchema":
    ctx = RefineCtx()
    if not self.tax_method and (self.tax_rule or self.opening_tax_value is not None):
      ctx.add("tax_method is required for a tax depreciation preview.", ["tax_method"])
    if self.tax_method == "rakenskapsenlig" and not self.tax_rule:
      ctx.add("tax_rule is required for räkenskapsenlig depreciation.", ["tax_rule"])
    if self.tax_method == "restvarde" and self.tax_rule:
      ctx.add("tax_rule is not valid for restvärdeavskrivning.", ["tax_rule"])
    ctx.done()
    return self


def _tax_election_invalid(ctx: RouteContext) -> Response:
  return error_response_from_code(
    "VALIDATION_ERROR",
    ctx.log,
    request_id=ctx.request_id,
    status=400,
    message_sv="Valet för skattemässig avskrivning är ogiltigt.",
    message_en="The tax depreciation election is invalid.",
  )


@router.get(f"{_P}/depreciation", summary="Proposed annual depreciation and the tax depreciation view", response_model=None)
@with_route_context("period.depreciation_preview")
async def depreciation_preview(request: Request, ctx: RouteContext, period_id: str) -> Response:
  try:
    query = validate_query(request.query_params, TaxPreviewQuerySchema, log=ctx.log, operation="period.depreciation_preview")
  except ValidationFailed as e:
    return e.response
  try:
    ordinary = await closing.propose_annual_postings(ctx.session, ctx.company_id, period_id)
    if query.tax_method:
      tax = await closing.preview_tax_depreciation_election(
        ctx.session,
        ctx.company_id,
        period_id,
        {"method": query.tax_method, "selected_rule": query.tax_rule, "opening_tax_value": query.opening_tax_value},
      )
    else:
      tax = await closing.load_tax_depreciation_view(ctx.session, ctx.company_id, period_id)
    return JSONResponse({"data": {**ordinary, "tax": tax}})
  except closing.TaxDepreciationValidationError:
    return _tax_election_invalid(ctx)
  except Exception as err:
    if _not_found(err):
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return error_response(err, ctx.log, request_id=ctx.request_id)


@router.put(f"{_P}/depreciation", summary="Save the tax depreciation election", response_model=None)
@with_route_context("period.tax_depreciation_save", require_write=True)
async def tax_depreciation_save(request: Request, ctx: RouteContext, period_id: str) -> Response:
  try:
    body = await validate_body(request, TaxElectionSchema)
  except ValidationFailed as e:
    return e.response
  try:
    tax = await closing.save_tax_depreciation_election(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      period_id,
      {
        "method": body.method,
        "selected_rule": body.selected_rule,
        "opening_tax_value": body.opening_tax_value,
        "elected_deduction": body.elected_deduction,
        "book_conformity_confirmed": body.book_conformity_confirmed,
      },
    )
    return JSONResponse({"data": tax})
  except closing.TaxDepreciationValidationError:
    return _tax_election_invalid(ctx)
  except closing.TaxDepreciationPeriodLockedError:
    return error_response_from_code("PERIOD_LOCKED", ctx.log, request_id=ctx.request_id)
  except Exception as err:
    if _not_found(err):
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return error_response(err, ctx.log, request_id=ctx.request_id)


def _locked(period: dict[str, Any]) -> bool:
  return bool(period["is_closed"] or period["closing_entry_id"] or period["locked_at"])


@router.post(f"{_P}/depreciation", summary="Post the annual depreciation", response_model=None)
@with_route_context("period.depreciation_commit", require_write=True)
async def depreciation_commit(request: Request, ctx: RouteContext, period_id: str) -> Response:
  try:
    body = zod_output(await validate_body(request, DepreciationCommitSchema))
  except ValidationFailed as e:
    return e.response
  try:
    period = await _period(ctx, period_id, "is_closed, locked_at, closing_entry_id")
    if period is None:
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    if _locked(period):
      return error_response_from_code("PERIOD_LOCKED", ctx.log, request_id=ctx.request_id)
    result = await closing.commit_annual_postings(ctx.session, ctx.company_id, ctx.user.id, period_id, asset_ids=body.get("asset_ids"))
    return JSONResponse({"data": result})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


# ── Year-end accruals (periodiseringar at the closing date) ──────────────────────────────────────────────────


@router.get(f"{_P}/accruals", summary="Year-end accrual proposals and auto-detected periodiseringar", response_model=None)
@with_route_context("period.accruals_preview")
async def accruals_preview(ctx: RouteContext, period_id: str) -> Response:
  try:
    # A signed-in member (this route takes no API key): the wizard's card lists each employee's days x day value.
    proposal = await closing.build_accruals_proposal(ctx.session, ctx.company_id, period_id, employee_detail=True)
    try:
      # A savepoint, so a refused read leaves the request's transaction usable, as each Supabase call stood alone.
      async with ctx.session.begin_nested():
        # Entity type picks the regelverk the materiality wording cites: K1 for enskild firma, K2 for AB.
        entity_type = await company_context.get_company_entity_type(ctx.session, ctx.company_id)
        auto_detected = await closing.detect_periodisering(ctx.session, ctx.company_id, period_id, entity_type=entity_type or None)
    except Exception as err:
      # Auto-detect is best-effort: a malformed invoice description must not break the preflight.
      ctx.log.warning("auto-detect failed", error=str(err))
      auto_detected = []
    return JSONResponse({"data": {**proposal, "autoDetected": auto_detected}})
  except Exception as err:
    if _not_found(err):
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    return error_response(err, ctx.log, request_id=ctx.request_id)


# Defense in depth on caller-supplied account numbers: the BAS class per accrual kind.
_EXPENSE_ACCOUNT = r"^[5-8]\d{3}$"
_REVENUE_ACCOUNT = r"^3\d{3}$"
_RESULT_ACCOUNT = re.compile(r"^[3-8]")

_PositiveAmount = Annotated[ZMoney, gt(0)]


class _VacationLiability(ZodModel):
  kind: Literal["vacation_liability_change"]


class _AuditFee(ZodModel):
  kind: Literal["audit_fee"]
  amount: _PositiveAmount
  liability_account: Literal["2991", "2992"] = OMIT


class _ManualPrepaid(ZodModel):
  kind: Literal["manual_prepaid_expense"]
  amount: _PositiveAmount
  expense_account: Annotated[ZString, regex(_EXPENSE_ACCOUNT)]
  prepaid_account: Annotated[ZString, regex(r"^17\d{2}$")]
  description: Annotated[ZString, min_len(1)]
  dimensions: DimensionsBagSchema = OMIT


class _ManualAccrued(ZodModel):
  kind: Literal["manual_accrued_expense"]
  amount: _PositiveAmount
  expense_account: Annotated[ZString, regex(_EXPENSE_ACCOUNT)]
  accrued_account: Annotated[ZString, regex(r"^29\d{2}$")]
  description: Annotated[ZString, min_len(1)]
  dimensions: DimensionsBagSchema = OMIT


class _DeferredRevenue(ZodModel):
  kind: Literal["deferred_revenue"]
  amount: _PositiveAmount
  revenue_account: Annotated[ZString, regex(_REVENUE_ACCOUNT)]
  deferred_account: Annotated[ZString, regex(r"^29\d{2}$")]
  description: Annotated[ZString, min_len(1)]
  dimensions: DimensionsBagSchema = OMIT


class _AccruedInterest(ZodModel):
  kind: Literal["accrued_interest"]
  amount: _PositiveAmount
  expense_account: Annotated[ZString, regex(_EXPENSE_ACCOUNT)]
  accrued_account: Annotated[ZString, regex(r"^29\d{2}$")]
  description: Annotated[ZString, min_len(1)]
  dimensions: DimensionsBagSchema = OMIT


class _AccruedUtility(ZodModel):
  kind: Literal["accrued_utility"]
  amount: _PositiveAmount
  expense_account: Annotated[ZString, regex(_EXPENSE_ACCOUNT)]
  accrued_account: Annotated[ZString, regex(r"^29\d{2}$")]
  description: Annotated[ZString, min_len(1)]
  dimensions: DimensionsBagSchema = OMIT


type _AccrualItem = Annotated[
  _VacationLiability | _AuditFee | _ManualPrepaid | _ManualAccrued | _DeferredRevenue | _AccruedInterest | _AccruedUtility, Field(discriminator="kind")
]


class AccrualsPostBodySchema(ZodModel):
  items: Annotated[list[_AccrualItem], min_len(1)]


def _tag_result_lines(lines: list[dict[str, Any]], dimensions: dict[str, str] | None) -> list[dict[str, Any]]:
  """The manual kinds' kostnadsställe/projekt bag tags the result leg (3xxx-8xxx); the interim leg stays untagged."""
  if not dimensions:
    return lines
  return [{**line, "dimensions": dimensions} if _RESULT_ACCOUNT.match(line["account_number"]) else line for line in lines]


def _escape_like(value: str) -> str:
  return re.sub(r"[\\%_]", lambda m: "\\" + m.group(0), value)


async def _existing_accrual_entry(ctx: RouteContext, period_id: str, item: Any) -> str | None:
  """A previously-posted accrual verifikat of the same kind in the period (the POST's idempotency), matched on the
  description prefix each calculator emits; the manual kinds include the user's description."""
  match item.kind:
    case "vacation_liability_change":
      pattern = "%semesterlöneskuld%"
    case "audit_fee":
      pattern = "%arvode för bokslut%" if (item.liability_account or "2992") == "2991" else "%arvode för revision%"
    case "manual_prepaid_expense":
      pattern = f"Periodisering: Förutbetald kostnad: {_escape_like(item.description)}%"
    case "manual_accrued_expense":
      pattern = f"Periodisering: Upplupen kostnad: {_escape_like(item.description)}%"
    case "deferred_revenue":
      pattern = f"Periodisering: Förutbetald intäkt: {_escape_like(item.description)}%"
    case "accrued_interest":
      pattern = f"Periodisering: Upplupen ränta: {_escape_like(item.description)}%"
    case _:
      pattern = f"Periodisering: Upplupen förbrukning: {_escape_like(item.description)}%"
  try:
    async with ctx.session.begin_nested():
      found = (
        await ctx.session.execute(
          text(
            "SELECT id FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND status = 'posted'"
            + " AND description ILIKE :pattern LIMIT 1"
          ),
          {"c": ctx.company_id, "p": period_id, "pattern": pattern},
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return None
  return str(found) if found is not None else None


async def _accrual_proposal(ctx: RouteContext, period_id: str, period: dict[str, Any], item: Any) -> Any:
  closing_date = period["period_end"]
  match item.kind:
    case "vacation_liability_change":
      return await closing.propose_vacation_liability_change(ctx.session, ctx.company_id, period_id, closing_date=closing_date)
    case "audit_fee":
      return closing.propose_audit_fee({"amount": item.amount, "closing_date": closing_date, "liability_account": item.liability_account})
    case "manual_prepaid_expense":
      return closing.propose_manual_prepaid(
        {
          "amount": item.amount,
          "expense_account": item.expense_account,
          "prepaid_account": item.prepaid_account,
          "description": item.description,
          "closing_date": closing_date,
        }
      )
    case "manual_accrued_expense":
      return closing.propose_manual_accrued(
        {
          "amount": item.amount,
          "expense_account": item.expense_account,
          "accrued_account": item.accrued_account,
          "description": item.description,
          "closing_date": closing_date,
        }
      )
    case "deferred_revenue":
      return closing.propose_revenue_deferral(
        {
          "amount": item.amount,
          "revenue_account": item.revenue_account,
          "deferred_account": item.deferred_account,
          "description": item.description,
          "closing_date": closing_date,
        }
      )
    case "accrued_interest":
      return closing.propose_accrued_interest(
        {
          "amount": item.amount,
          "expense_account": item.expense_account,
          "accrued_account": item.accrued_account,
          "description": item.description,
          "closing_date": closing_date,
        }
      )
    case "accrued_utility":
      return closing.propose_accrued_utility(
        {
          "amount": item.amount,
          "expense_account": item.expense_account,
          "accrued_account": item.accrued_account,
          "description": item.description,
          "closing_date": closing_date,
        }
      )
  return None


@router.post(f"{_P}/accruals", summary="Post year-end accruals", response_model=None)
@with_route_context("period.accruals_post", require_write=True)
async def accruals_post(request: Request, ctx: RouteContext, period_id: str) -> Response:
  try:
    body = await validate_body(request, AccrualsPostBodySchema)
  except ValidationFailed as e:
    return e.response
  try:
    period = await _period(ctx, period_id, "id, name, period_end, is_closed, locked_at, closing_entry_id")
    if period is None:
      return error_response_from_code("PERIOD_NOT_FOUND", ctx.log, request_id=ctx.request_id)
    if _locked(period):
      return error_response_from_code("PERIOD_LOCKED", ctx.log, request_id=ctx.request_id)

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in body.items:
      # Idempotency: a re-run wizard or a retried request must not post a duplicate of the same kind.
      existing_id = await _existing_accrual_entry(ctx, period_id, item)
      if existing_id:
        skipped.append({"kind": item.kind, "existing_entry_id": existing_id, "reason": "already_posted"})
        continue
      proposal = await _accrual_proposal(ctx, period_id, period, item)
      if not proposal:
        continue
      # Vacation-liability adjustments carry forward (no reverses_on), so they read as a bokslutsjustering.
      description = (
        f"Periodisering: {proposal['label']} (vänds {proposal['reverses_on']})" if proposal.get("reverses_on") else f"Bokslutsjustering: {proposal['label']}"
      )
      # Posting port (step 2g): the engine gets the input unchanged; while POSTING_EVENTS is on, the periodisering's event
      # (ledger.accrual, or payroll.vacation_liability_adjusted: yearEndAccrualBusinessEvent, basis user_created) is
      # recorded first and linked to the draft before a number is drawn. The port and its mode are bookkeeping.api.18
      # (api.bookkeeping.posting_mode is still a stub) and the event bookkeeping.api.13, so this is the port's `off`
      # path, the TS default: createJournalEntry with no business event.
      entry = await engine.create_journal_entry(
        ctx.session,
        ctx.company_id,
        ctx.user.id,
        {
          "fiscal_period_id": period_id,
          "entry_date": period["period_end"],
          "description": description,
          "source_type": "manual",
          "voucher_series": "A",
          "lines": _tag_result_lines(proposal["lines"], getattr(item, "dimensions", None)),
        },
      )
      created.append({"kind": item.kind, "entry": entry, "reverses_on": proposal.get("reverses_on")})
    return JSONResponse({"data": {"created": created, "skipped": skipped}})
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)


# ── Bokslutsdispositioner ────────────────────────────────────────────────────────────────────────────────────

# Canonical bokslut order: återföring → överavskrivningar → SLP → avsättning → bolagsskatt. Each calculator re-reads
# the trial balance, so earlier items must post before later ones see their effect; SLP before avsättning because the
# 25 % cap applies to the result after the SLP cost (IL 30 kap 5 §).
DISPOSITION_ORDER = {
  "periodiseringsfond_ateforing": 0,
  "overavskrivningar": 1,
  "sarskild_loneskatt": 2,
  "periodiseringsfond_avsattning": 3,
  "bolagsskatt": 4,
}


async def _dispositions_gate(ctx: RouteContext, op_log: Logger) -> Response | None:
  """Every write is refused for a legal form without corporate-tax dispositions (companies.entity_type)."""
  form = await resolve_company_entity_type(ctx.session, ctx.company_id)
  if supports_corporate_tax_dispositions(form):
    return None
  return error_response_from_code("YEAR_END_DISPOSITIONS_WRONG_LEGAL_FORM", op_log, request_id=ctx.request_id, details={"entity_type": form})


@router.get(f"{_P}/bokslutsdispositioner", summary="The bokslutsdispositioner proposal", response_model=None)
@with_route_context("period.bokslutsdispositioner_preview")
async def dispositioner_preview(ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    return JSONResponse({"data": await closing.build_dispositions_proposal(ctx.session, ctx.company_id, period_id)})
  except Exception as err:
    if _not_found(err):
      return error_response_from_code("PERIOD_NOT_FOUND", op_log, request_id=ctx.request_id)
    op_log.error("bokslutsdispositioner preview failed", error=repr(err))
    return error_response(err, op_log, request_id=ctx.request_id)


_MAX_ADJUSTMENT = 1_000_000_000_000


class _ManualAdjustments(ZodModel):
  nonDeductibleExpenses: Annotated[ZMoney, gte(0), lte(_MAX_ADJUSTMENT)]
  nonTaxableIncome: Annotated[ZMoney, gte(0), lte(_MAX_ADJUSTMENT)]
  # INK2S 4.14 a; defaulted so an older client keeps saving the other two.
  deficitCarryforward: Annotated[ZMoney, gte(0), lte(_MAX_ADJUSTMENT)] = Decimal(0)


class DispositionsPutBodySchema(ZodModel):
  manualAdjustments: _ManualAdjustments
  # Keyed by account number: the detected list depends on the legal form; the service ignores accounts it does not
  # detect for this company.
  detectedAccounts: dict[Annotated[ZString, regex(ACCOUNT_NUMBER_RE)], ZBool]


@router.put(f"{_P}/bokslutsdispositioner", summary="Save the manual tax adjustments", response_model=None)
@with_route_context("period.bokslutsdispositioner_adjustments", require_write=True)
async def dispositioner_adjustments(request: Request, ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    body = zod_output(await validate_body(request, DispositionsPutBodySchema))
  except ValidationFailed as e:
    return e.response
  try:
    refused = await _dispositions_gate(ctx, op_log)
    if refused is not None:
      return refused
    period = await _period(ctx, period_id, "id, is_closed, locked_at, closing_entry_id")
    if period is None:
      return error_response_from_code("PERIOD_NOT_FOUND", op_log, request_id=ctx.request_id)
    if _locked(period):
      return error_response_from_code("PERIOD_LOCKED", op_log, request_id=ctx.request_id)
    await closing.save_tax_adjustments(ctx.session, ctx.company_id, period_id, ctx.user.id, body)
    return JSONResponse({"data": await closing.build_dispositions_proposal(ctx.session, ctx.company_id, period_id)})
  except Exception as err:
    if re.search(r"locked for tax adjustments", str(err), re.I):
      return error_response_from_code("PERIOD_LOCKED", op_log, request_id=ctx.request_id)
    op_log.error("bokslutsdispositioner adjustments failed", error=repr(err))
    return error_response(err, op_log, request_id=ctx.request_id)


class _Bolagsskatt(ZodModel):
  model_config = ConfigDict(extra="forbid")

  kind: Literal["bolagsskatt"]


class _Slp(ZodModel):
  kind: Literal["sarskild_loneskatt"]
  manualAdjustment: ZMoney = OMIT


_Rate = Annotated[ZNumber, gte(0), lte(0.2)]


class _Avsattning(ZodModel):
  kind: Literal["periodiseringsfond_avsattning"]
  # Bounded: an inflated rate would inflate the cap base past the legal 25 % avsättning limit (IL 30 kap).
  schablonintaktRate: _Rate = OMIT
  desiredAmount: Annotated[ZMoney, gt(0)] = OMIT


class _Ateforing(ZodModel):
  kind: Literal["periodiseringsfond_ateforing"]
  returns: dict[ZString, Annotated[ZMoney, gte(0)]] = Field(default_factory=dict)
  schablonintaktRate: _Rate = OMIT


class _Overavskrivningar(ZodModel):
  kind: Literal["overavskrivningar"]
  additionalAmount: ZMoney
  # Asset category for BAS account selection; defaults to maskiner & inventarier (8853/2153).
  category: Literal["machinery_equipment", "building", "immaterial", "group"] = OMIT


type _DispositionItem = Annotated[_Bolagsskatt | _Slp | _Avsattning | _Ateforing | _Overavskrivningar, Field(discriminator="kind")]


class DispositionsPostBodySchema(ZodModel):
  items: Annotated[list[_DispositionItem], min_len(1)]


class TaxProvisionConflictError(Exception):
  def __init__(self, booked_amount: Decimal, expected_amount: Decimal) -> None:
    super().__init__("Booked corporate tax differs from the current calculation")
    self.booked_amount = booked_amount
    self.expected_amount = expected_amount


class OveravskrivningarConflictError(Exception):
  name = "OveravskrivningarConflictError"

  def __init__(self, message: str, message_en: str) -> None:
    super().__init__(message)
    self.message_en = message_en


def _d(value: Any) -> Decimal:
  """A calculator amount (a JS number) as a Decimal."""
  if isinstance(value, Decimal):
    return value
  if value is None:
    return Decimal(0)
  return Decimal(str(value))


def _schablonintakt(existing: list[dict[str, Any]], rate: Any) -> Decimal:
  """Σ max(0, opening_balance) × rate, in the doubles JS summed, then Math.round (whole kronor)."""
  total = 0.0
  for fund in existing:
    total += max(0.0, to_double(_d(fund["opening_balance"]))) * to_double(_d(rate))
  return Decimal(int(js_math_round(total)))


async def _compute_disposition(ctx: RouteContext, item: Any, period: dict[str, Any], fiscal_year: int) -> dict[str, Any] | None:
  session, company_id, period_id = ctx.session, ctx.company_id, period["id"]
  match item.kind:
    case "bolagsskatt":
      # Dispositions are booked as source_type 'year_end', which the income statement excludes: add the posted ones
      # back (bolagsskatt is sorted last, so they are committed by now).
      income_statement = await reports.generate_income_statement(session, company_id, period_id)
      dispositions_effect = await closing.sum_posted_year_end_dispositions(session, company_id, period_id)
      tax_adjustments = await closing.load_tax_adjustment_snapshot(session, company_id, period_id)
      booked_tax = _d(await closing.get_booked_bolagsskatt(session, company_id, period_id))
      existing_fonder = await closing.list_existing_periodiseringsfonder(
        session, company_id, period["period_end"], period["period_start"], period["opening_balance_entry_id"]
      )
      rate = closing.resolve_schablonintakt_rate(fiscal_year, existing_fonder)
      schablonintakt = _schablonintakt(existing_fonder, rate)
      manually_booked_tax = max(Decimal(0), booked_tax - _d(dispositions_effect["taxProvisionPortion"]))
      proposal = await closing.calculate_bolagsskatt(
        session,
        company_id,
        period_id,
        {
          "resultBeforeTaxOverride": _d(income_statement["net_result"]) + _d(dispositions_effect["total"]) + manually_booked_tax,
          "manualAdjustments": {
            "nonDeductibleExpenses": _d(tax_adjustments["nonDeductibleExpenses"]),
            "nonTaxableIncome": _d(tax_adjustments["nonTaxableIncome"]),
            "deficitCarryforward": _d(tax_adjustments.get("deficitCarryforward")),
            "schablonintaktPeriodiseringsfond": schablonintakt,
          },
        },
      )
      expected_tax = _d(proposal["amount"]) if proposal else Decimal(0)
      if booked_tax > 0 and booked_tax == expected_tax:
        return None
      if booked_tax > 0:
        raise TaxProvisionConflictError(booked_tax, expected_tax)
      return proposal if proposal and _d(proposal["amount"]) > 0 else None
    case "sarskild_loneskatt":
      # Already posted (a resumed run or a duplicate POST): the calculator is not posted-aware.
      posted = await closing.sum_posted_year_end_dispositions(session, company_id, period_id)
      if _d(posted["slpPortion"]) != 0:
        return None
      return await closing.calculate_sarskild_loneskatt(session, company_id, period_id, {"manualAdjustment": item.manualAdjustment})
    case "periodiseringsfond_avsattning":
      # Re-derive the cap base from current state so a desiredAmount above 25 % of the skattemässigt resultat is
      # impossible.
      income_statement = await reports.generate_income_statement(session, company_id, period_id)
      existing = await closing.list_existing_periodiseringsfonder(
        session, company_id, period["period_end"], period["period_start"], period["opening_balance_entry_id"]
      )
      rate = closing.resolve_schablonintakt_rate(fiscal_year, existing, item.schablonintaktRate)
      # Schablonintäkt applies to the fond balance at the START of the tax year (IL 30 kap 6a §).
      schablonintakt = _schablonintakt(existing, rate)
      # A previous avsättning in this bokslut consumes cap headroom: the current cohort account's growth in the period.
      cohort = closing.get_periodiseringsfond_cohort_account(fiscal_year)
      current = next((f for f in existing if f["account_number"] == cohort), None)
      already_provisioned = max(Decimal(0), _d(current["balance"]) - max(Decimal(0), _d(current["opening_balance"]))) if current else Decimal(0)
      # A posted current-year allocation is a completed user decision: never propose an unsolicited increment.
      if already_provisioned > 0:
        return None
      posted_effect = await closing.sum_posted_year_end_dispositions(session, company_id, period_id)
      tax_adjustments = await closing.load_tax_adjustment_snapshot(session, company_id, period_id)
      base = (
        _d(income_statement["net_result"])
        + _d(posted_effect["total"])
        + already_provisioned
        + schablonintakt
        + _d(tax_adjustments["nonDeductibleExpenses"])
        - _d(tax_adjustments["nonTaxableIncome"])
        - _d(tax_adjustments.get("deficitCarryforward"))
      )
      return closing.propose_avsattning(
        {
          "skattemassigtResultatBeforeAvsattning": base,
          "desiredAmount": item.desiredAmount,
          "fiscalYear": fiscal_year,
          "alreadyProvisioned": already_provisioned,
        }
      )
    case "periodiseringsfond_ateforing":
      # Recomputed server-side so nobody returns more than is on the books.
      existing = await closing.list_existing_periodiseringsfonder(
        session, company_id, period["period_end"], period["period_start"], period["opening_balance_entry_id"]
      )
      result = closing.propose_ateforing(
        existing, {"returns": item.returns, "schablonintakt_rate": closing.resolve_schablonintakt_rate(fiscal_year, existing, item.schablonintaktRate)}
      )
      if not result["proposals"]:
        return None
      return _merge_ateforing(result["proposals"])
    case "overavskrivningar":
      if item.category and item.category != "machinery_equipment":
        raise OveravskrivningarConflictError(
          "Den automatiska beräkningen omfattar endast maskiner och inventarier enligt IL 18 kap.",
          "The automatic calculation only covers machinery and equipment under Chapter 18 of the Income Tax Act.",
        )
      calculation = await closing.calculate_overavskrivningar({"session": session, "company_id": company_id, "fiscal_period": period})
      if calculation["status"] == "blocked":
        raise OveravskrivningarConflictError(
          calculation.get("warning") or "Överavskrivningen kan inte beräknas säkert.",
          "The excess depreciation cannot be calculated safely.",
        )
      if not calculation.get("proposal"):
        return None
      requested = round_ore(item.additionalAmount)
      signed = calculation["proposal"].get("signedAmount")
      maximum = _d(signed if signed is not None else calculation["proposal"]["amount"])
      invalid_increase = maximum > 0 and (requested <= 0 or requested > maximum)
      invalid_release = maximum < 0 and requested != maximum
      if invalid_increase or invalid_release:
        raise OveravskrivningarConflictError(
          "Beloppet är inte längre giltigt. Ladda om bokslutet och använd den aktuella beräkningen.",
          "The amount is no longer valid. Reload the year-end flow and use the current calculation.",
        )
      return closing.propose_overavskrivningar(
        {"additionalAmount": requested, "category": "machinery_equipment", "computation": calculation["proposal"].get("computation")}
      )
  return None


def _merge_ateforing(proposals: list[dict[str, Any]]) -> dict[str, Any]:
  return {
    "kind": "periodiseringsfond_ateforing",
    "label": "Återföring periodiseringsfond",
    "description": ", ".join(p["label"] for p in proposals),
    "amount": sum((_d(p["amount"]) for p in proposals), Decimal(0)),
    "lines": [line for p in proposals for line in p["lines"]],
    "warnings": [w for p in proposals for w in p["warnings"]],
  }


@router.post(f"{_P}/bokslutsdispositioner", summary="Post the chosen bokslutsdispositioner", response_model=None)
@with_route_context("period.bokslutsdispositioner_post", require_write=True)
async def dispositioner_post(request: Request, ctx: RouteContext, period_id: str) -> Response:
  op_log = ctx.log.bind(periodId=period_id)
  try:
    body = await validate_body(request, DispositionsPostBodySchema)
  except ValidationFailed as e:
    return e.response
  try:
    refused = await _dispositions_gate(ctx, op_log)
    if refused is not None:
      return refused
    period = await _period(ctx, period_id, "id, name, period_start, period_end, opening_balance_entry_id, is_closed, locked_at, closing_entry_id")
    if period is None:
      return error_response_from_code("PERIOD_NOT_FOUND", op_log, request_id=ctx.request_id)
    if _locked(period):
      return error_response_from_code("PERIOD_LOCKED", op_log, request_id=ctx.request_id)

    fiscal_year = int(period["period_end"][0:4])
    created: list[dict[str, Any]] = []
    # Canonical bokslut order regardless of the client's array order. Not one transaction (Accounted's known
    # limitation, SOC 2 PI1.3): each item posts its own verifikat; a re-POST omitting committed kinds recovers.
    for item in sorted(body.items, key=lambda i: DISPOSITION_ORDER[i.kind]):
      proposal = await _compute_disposition(ctx, item, period, fiscal_year)
      if not proposal:
        continue
      entry = await engine.create_journal_entry(
        ctx.session,
        ctx.company_id,
        ctx.user.id,
        {
          "fiscal_period_id": period_id,
          "entry_date": period["period_end"],
          "description": f"Bokslutsdisposition: {proposal['label']}",
          "source_type": "year_end",
          "source_id": period_id if item.kind == "bolagsskatt" else None,
          "voucher_series": "A",
          "lines": proposal["lines"],
        },
      )
      created.append({"kind": item.kind, "entry": entry})
    return JSONResponse({"data": {"created": created}})
  except OveravskrivningarConflictError as err:
    return error_response_from_code("CONFLICT", op_log, request_id=ctx.request_id, message_sv=str(err), message_en=err.message_en)
  except TaxProvisionConflictError as err:
    return error_response_from_code(
      "CONFLICT",
      op_log,
      request_id=ctx.request_id,
      message_sv="Bolagsskatt finns redan bokförd med ett annat belopp. Rätta den befintliga verifikationen med en ändringsverifikation innan du fortsätter.",
      message_en="Corporate tax is already posted with a different amount. Correct the existing voucher before continuing.",
      details={"bookedAmount": to_double(err.booked_amount), "expectedAmount": to_double(err.expected_amount)},
    )
  except Exception as err:
    if (
      isinstance(err, BookkeepingDatabaseError)
      and getattr(err, "operation", None) == "create_draft_entry"
      and "uq_year_end_corporate_tax_per_period" in (getattr(err, "cause", None) or "")
    ):
      return error_response_from_code(
        "CONFLICT",
        op_log,
        request_id=ctx.request_id,
        message_sv="Bolagsskatten bokförs redan. Ladda om sidan innan du fortsätter.",
        message_en="Corporate tax is already being posted. Reload the page before continuing.",
      )
    op_log.error("bokslutsdispositioner post failed", error=repr(err))
    return error_response(err, op_log, request_id=ctx.request_id)
