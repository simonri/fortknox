"""What a person says of the momsdeklaration's findings (ports of src/app/api/reports/vat-declaration/check-reviews and
not-momsredovisning):

/reports/vat-declaration/check-reviews        a WARNING of "Kontroll av underlaget" reviewed for the period; it applies while the
                                              finding's figures are unchanged, and an ERROR is never reviewable
/reports/vat-declaration/not-momsredovisning  "rättelse, inte momsredovisning": a posted verifikat the momsredovisning shapes catch
                                              is read by the rutor and stops counting as the period's momsredovisning
"""

from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.common.api_schemas._shared import Uuid
from api.common.api_schemas.periods import MarkVatCheckReviewedSchema, VatCheckReviewTargetSchema, VatFilingPeriodSchema
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel
from api.reports import vat_declaration
from api.reports.endpoints import data_response, refused, router
from api.vat import check_review_service, check_review_store, momsredovisning_marks

__all__ = ["router"]


class _PeriodQuery(VatFilingPeriodSchema):
  fiscal_period_id: Uuid = OMIT


class _EntryTarget(ZodModel):
  journal_entry_id: Uuid


async def _period_dates(request: Request, ctx: RouteContext) -> dict[str, Any]:
  query = validate_query(request.query_params, _PeriodQuery)
  dates = await vat_declaration.resolve_period_dates(ctx.session, ctx.company_id, query.period_type, query.year, query.period, query.fiscal_period_id)
  return {"start": dates["start"], "end": dates["end"]}


def _target(asked: VatCheckReviewTargetSchema) -> check_review_service.VatCheckReviewTarget:
  return check_review_service.VatCheckReviewTarget(
    period_type=asked.period_type, year=asked.year, period=asked.period, fiscal_period_id=asked.fiscal_period_id, check_code=asked.check_code
  )


def _answer(ctx: RouteContext, result: dict[str, Any]) -> Response:
  return data_response(result["data"]) if result["ok"] else refused(ctx, result["code"])


@router.get("/reports/vat-declaration/check-reviews", summary="The reviewed warnings of a VAT period", response_model=None)
@with_route_context("report.vat_check_reviews.list")
async def list_check_reviews(request: Request, ctx: RouteContext) -> Response:
  try:
    period = await _period_dates(request, ctx)
  except ValidationFailed as failed:
    return failed.response
  return data_response(await check_review_store.list_vat_check_reviews(ctx.session, ctx.company_id, period, with_labels=True))


@router.post("/reports/vat-declaration/check-reviews", summary="Mark a VAT period's warning reviewed", response_model=None)
@with_route_context("report.vat_check_reviews.mark", require_write=True)
async def mark_check_reviewed(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, MarkVatCheckReviewedSchema)
  except ValidationFailed as failed:
    return failed.response
  return _answer(
    ctx,
    await check_review_service.mark_vat_check_reviewed(
      ctx.session, ctx.company_id, ctx.user.id, _target(body), note=body.note, expected_fingerprint=body.expected_fingerprint, source="web"
    ),
  )


@router.delete("/reports/vat-declaration/check-reviews", summary="Take back a VAT warning's review", response_model=None)
@with_route_context("report.vat_check_reviews.withdraw", require_write=True)
async def withdraw_check_review(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, VatCheckReviewTargetSchema)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await check_review_service.withdraw_vat_check_review(ctx.session, ctx.company_id, ctx.user.id, _target(query), source="web"))


@router.get("/reports/vat-declaration/not-momsredovisning", summary="The period's verifikat marked as no momsredovisning", response_model=None)
@with_route_context("report.vat_momsredovisning_mark.list")
async def list_not_momsredovisning(request: Request, ctx: RouteContext) -> Response:
  try:
    period = await _period_dates(request, ctx)
  except ValidationFailed as failed:
    return failed.response
  return data_response(await momsredovisning_marks.list_marked_in_period(ctx.session, ctx.company_id, period))


@router.post("/reports/vat-declaration/not-momsredovisning", summary="Mark a verifikat as no momsredovisning", response_model=None)
@with_route_context("report.vat_momsredovisning_mark.mark", require_write=True)
async def mark_not_momsredovisning(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, _EntryTarget)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await momsredovisning_marks.mark_not_momsredovisning(ctx.session, ctx.company_id, ctx.user.id, body.journal_entry_id))


@router.delete("/reports/vat-declaration/not-momsredovisning", summary="Take back the mark on a verifikat", response_model=None)
@with_route_context("report.vat_momsredovisning_mark.withdraw", require_write=True)
async def withdraw_not_momsredovisning(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, _EntryTarget)
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await momsredovisning_marks.withdraw_not_momsredovisning(ctx.session, ctx.company_id, ctx.user.id, query.journal_entry_id))
