"""The attest of supplier invoices, signed in: ports of src/app/api/supplier-invoices/[id]/attestations, [id]/reject,
attest-policy, attest-policy/mail and attest-policy/substitutes (purchasing.api.07).

  GET    /supplier-invoices/{id}/attestations                 where the attest stands (attest_service.py)
  POST   /supplier-invoices/{id}/reject                       "Neka"
  GET    /supplier-invoices/attest-policy                     the settings section "Attest" (attest_settings.py)
  PUT    /supplier-invoices/attest-policy                     save the policy, owners and admins
  PUT    /supplier-invoices/attest-policy/mail                the user's own switch for the attest mail
  POST   /supplier-invoices/attest-policy/substitutes         name a substitute for a period
  DELETE /supplier-invoices/attest-policy/substitutes/{id}    remove one, ending it at once
"""

from typing import Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.agent import service as agent
from api.auth.service import is_company_admin
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.rows import pg_value
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.supplier_invoices import attest_service
from api.supplier_invoices.attest_inputs import AttestMailPreferenceBody, AttestPolicyInput, AttestRejectBody, AttestSubstituteInput
from api.supplier_invoices.attest_settings import load_attest_settings_view, save_attest_mail_preference
from api.supplier_invoices.invoice_endpoints import operation_context
from api.supplier_invoices.router import router


def _answer(ctx: RouteContext, outcome: OperationOutcome) -> Response:
  if not outcome.ok:
    return agent.session_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": pg_value(outcome.preview if outcome.dry_run else outcome.data)})


async def _settings_view(ctx: RouteContext) -> Response:
  return JSONResponse({"data": pg_value(await load_attest_settings_view(ctx.session, ctx.company_id, ctx.user.id))})


@router.get("/supplier-invoices/{invoice_id}/attestations", summary="Where the attest of a supplier invoice stands", response_model=None)
@with_route_context("supplier_invoice.attestations")
async def get_supplier_invoice_attestations(ctx: RouteContext, invoice_id: str) -> Response:
  """Who attested, who is left, the latest rejection and its comment, every decision, and whether the signed-in user may
  attest or reject it now."""
  return _answer(ctx, await attest_service.get_supplier_invoice_attest_state(operation_context(ctx), invoice_id))


@router.post("/supplier-invoices/{invoice_id}/reject", summary="Reject the attest of a supplier invoice", response_model=None)
@with_route_context("supplier_invoice.reject")
async def reject_supplier_invoice(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """ "Neka", with an optional comment. The round starts over: approvals so far stop counting and the mail's links stop
  working. Whoever may approve may reject, a viewer the policy names included."""
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, AttestRejectBody, log=ctx.log, operation="supplier_invoice.reject"))
  except ValidationFailed as failed:
    return failed.response
  return _answer(ctx, await attest_service.reject_supplier_invoice(operation_context(ctx), invoice_id, comment=body.get("comment"), source="app"))


@router.get("/supplier-invoices/attest-policy", summary="The attest settings", response_model=None)
@with_route_context("supplier_invoice.attest_policy.read")
async def get_attest_policy(ctx: RouteContext) -> Response:
  return await _settings_view(ctx)


@router.put("/supplier-invoices/attest-policy", summary="Save the attest policy", response_model=None)
@with_route_context("supplier_invoice.attest_policy.update", require_admin=True)
async def put_attest_policy(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, AttestPolicyInput, log=ctx.log, operation="supplier_invoice.attest_policy.update"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await attest_service.save_attest_policy(operation_context(ctx), body)
  return await _settings_view(ctx) if outcome.ok else _answer(ctx, outcome)


@router.put("/supplier-invoices/attest-policy/mail", summary="Switch the attest mail on or off for yourself", response_model=None)
@with_route_context("supplier_invoice.attest_mail.update")
async def put_attest_mail_preference(request: Request, ctx: RouteContext) -> Response:
  """A personal preference: any member, their own row only."""
  try:
    body = zod_output(await validate_body(request, AttestMailPreferenceBody, log=ctx.log, operation="supplier_invoice.attest_mail.update"))
  except ValidationFailed as failed:
    return failed.response
  await save_attest_mail_preference(ctx.session, ctx.user.id, body["enabled"])
  return JSONResponse({"data": {"enabled": body["enabled"]}})


@router.post("/supplier-invoices/attest-policy/substitutes", summary="Name a substitute attester", response_model=None)
@with_route_context("supplier_invoice.attest_substitute.create")
async def post_attest_substitute(request: Request, ctx: RouteContext) -> Response:
  """Owners and admins for anyone, anyone else for themselves. Answers the settings section as it reads after."""
  try:
    body = zod_output(await validate_body(request, AttestSubstituteInput, log=ctx.log, operation="supplier_invoice.attest_substitute.create"))
  except ValidationFailed as failed:
    return failed.response
  outcome = await attest_service.add_attest_substitute(operation_context(ctx), body, is_admin=await is_company_admin(ctx.session, ctx.company_id))
  return await _settings_view(ctx) if outcome.ok else _answer(ctx, outcome)


@router.delete("/supplier-invoices/attest-policy/substitutes/{substitute_id}", summary="Remove a substitute attester", response_model=None)
@with_route_context("supplier_invoice.attest_substitute.delete")
async def delete_attest_substitute(ctx: RouteContext, substitute_id: str) -> Response:
  """Owners and admins remove any, the attester who is away their own. Answers the settings section."""
  if not is_uuid(substitute_id):
    return error_response_from_code("ATTEST_SUBSTITUTE_NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="substitute id is not a uuid")
  is_admin = await is_company_admin(ctx.session, ctx.company_id)
  outcome = await attest_service.remove_attest_substitute(operation_context(ctx), substitute_id, is_admin=is_admin)
  return await _settings_view(ctx) if outcome.ok else _answer(ctx, outcome)
