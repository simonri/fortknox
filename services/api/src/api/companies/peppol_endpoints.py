"""Peppol receiving settings (ports of src/app/api/settings/peppol/route.ts and peppol/access/route.ts,
tenancy.api.01):

  GET    /settings/peppol         receiving status for the active company
  POST   /settings/peppol         publish the company's Peppol identifier for receiving
  DELETE /settings/peppol         withdraw the identifier from the Access Point
  POST   /settings/peppol/access  ask for Peppol access (the request row; the plan rule answers at once)

The gates and the registry live in invoicing (lib/invoices/peppol-*), shared with the v1 operations; these doors map
their outcomes onto the dashboard envelope. Accounted's maxDuration of 90 s (the connector waits up to 50 s for a
registration call) has no Fortknox counterpart: the API has no platform timeout to outlast.
"""

from collections.abc import Mapping
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from api.agent import service as operations
from api.common.errors import error_response, error_response_from_code
from api.common.http import private_no_store
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.companies.router import router
from api.invoices import service as invoices


def registration_payload(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
  """The minimized row for the settings page. `last_error` stays server-side (raw provider prose for ops); the page
  translates `last_error_code`. Whether a stored code is worth retrying is decided here, next to the registry."""
  if not row:
    return None
  return {
    "id": row["id"],
    "provider": row["provider"],
    "participant_scheme": row["participant_scheme"],
    "participant_identifier": row["participant_identifier"],
    "status": row["status"],
    "registered_at": row["registered_at"],
    "deregistered_at": row["deregistered_at"],
    "last_error_code": row["last_error_code"],
    "stale_pending": invoices.is_stale_peppol_pending(row),
    "can_retry": invoices.can_retry_peppol_registration(row),
    "updated_at": row["updated_at"],
  }


def _verdict_context(reason: str | None, code: str | None) -> dict[str, Any]:
  """A transport verdict's hosted detail and code travel in `details`; the pair also goes to the log."""
  joined = ": ".join(part for part in (code, reason) if part)
  return {"reason": joined or None, "details": {"reason": reason, "code": code}}


def is_transport_verdict_code(code: str | None) -> bool:
  return code in ("PEPPOL_REGISTRATION_REJECTED", "PEPPOL_REGISTRATION_FAILED")


def _ctx(ctx: RouteContext) -> invoices.PeppolOperationContext:
  return invoices.PeppolOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


@router.get("/settings/peppol", summary="Peppol receiving status for the active company", response_model=None)
@with_route_context("settings.peppol.get")
async def get_peppol(ctx: RouteContext) -> Response:
  outcome = await invoices.get_peppol_registration_status(_ctx(ctx))
  if not outcome.ok:
    return private_no_store(operations.session_failure_response(outcome, ctx.log, ctx.request_id))
  if outcome.dry_run:
    return private_no_store(_json({"data": outcome.preview}))
  return private_no_store(_json({"data": {**outcome.data, "registration": registration_payload(outcome.data.get("registration"))}}))


@router.post("/settings/peppol", summary="Register the company for Peppol receiving", response_model=None)
@with_route_context("settings.peppol.register", require_write=True)
async def register_peppol(ctx: RouteContext) -> Response:
  outcome = await invoices.register_peppol_participant(_ctx(ctx))
  if not outcome.ok:
    if outcome.error is not None:
      return private_no_store(error_response(outcome.error, ctx.log, request_id=ctx.request_id))
    if is_transport_verdict_code(outcome.code):
      details = outcome.details or {}
      return private_no_store(
        error_response_from_code(outcome.code or "", ctx.log, request_id=ctx.request_id, **_verdict_context(details.get("reason"), details.get("code")))
      )
    return private_no_store(error_response_from_code(outcome.code or "", ctx.log, request_id=ctx.request_id))
  if outcome.dry_run:
    return private_no_store(_json({"data": outcome.preview}))
  return private_no_store(_json({"data": {"registration": registration_payload(outcome.data.get("registration"))}}, status_code=201))


@router.delete("/settings/peppol", summary="Withdraw the company's Peppol identifier", response_model=None)
@with_route_context("settings.peppol.deregister", require_write=True)
async def deregister_peppol(ctx: RouteContext) -> Response:
  transport = invoices.resolve_peppol_transport()
  if transport is None:
    return private_no_store(error_response_from_code("PEPPOL_TRANSPORT_UNAVAILABLE", ctx.log, request_id=ctx.request_id))
  try:
    result = await invoices.deregister_company_from_peppol_receiving(ctx.session, ctx.company_id, transport)
    if not result.ok:
      extra = _verdict_context(result.detail, result.reason) if is_transport_verdict_code(result.code) else {}
      return private_no_store(error_response_from_code(result.code or "", ctx.log, request_id=ctx.request_id, **extra))
    # The company switched receiving off: that is its choice now, kept through a pause so a plan that comes back does
    # not republish the id.
    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(text("UPDATE peppol_access SET receive_enabled = false WHERE company_id = :c"), {"c": ctx.company_id})
    except SQLAlchemyError as e:
      raise RuntimeError(f"Failed to record the receiving choice: {e}") from e
    return private_no_store(_json({"data": {"registration": registration_payload(result.registration)}}))
  except Exception as err:
    return private_no_store(error_response(err, ctx.log, request_id=ctx.request_id))


@router.post("/settings/peppol/access", summary="Ask for Peppol access", response_model=None)
@with_route_context("settings.peppol.access.request", require_write=True)
async def request_peppol_access(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, invoices.peppol_access_request_schema())
  except ValidationFailed as failed:
    return failed.response
  # The door passes no requester address any more: the plan rule answers at once instead of an operator mail
  # (invoicing.delta.16 brings the service to the pin).
  outcome = await invoices.request_peppol_access_for_company(_ctx(ctx), body, requester_email=None)
  if not outcome.ok:
    return private_no_store(operations.session_failure_response(outcome, ctx.log, ctx.request_id))
  if outcome.dry_run:
    return private_no_store(_json({"data": outcome.preview}))
  # `plan_required` as the service answers it (undefined, so left out, until the service names it).
  data = {"access": outcome.data["access"], **({"plan_required": outcome.data["plan_required"]} if "plan_required" in outcome.data else {})}
  return private_no_store(_json({"data": data}, status_code=201 if outcome.data.get("created") else 200))
