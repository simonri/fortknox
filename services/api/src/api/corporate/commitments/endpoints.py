"""Avtal och åtaganden (ports of src/app/api/commitments/**/route.ts). No gate here: outside the Bolaget rollout the services
answer 404 COMMITMENTS_UNAVAILABLE."""

from fastapi import Request
from starlette.responses import Response

from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.route_context import RouteContext, with_route_context
from api.corporate.commitments import agreements, group_links, securities
from api.corporate.commitments.schemas import (
  CreateAgreementBody,
  CreateGroupLinkBody,
  CreateSecurityBody,
  EndAgreementBody,
  UpdateAgreementBody,
  UpdateGroupLinkBody,
  UpdateSecurityBody,
)
from api.corporate.http import data_response, outcome_response, read_body
from api.corporate.router import router
from api.corporate.session import operation_context


@router.get("/commitments", summary="Everything the Avtal och åtaganden page shows", response_model=None)
@with_route_context("commitments.overview")
async def get_commitments(ctx: RouteContext) -> Response:
  """The agreements with their next payment and dates, the payments due in the next 90 days and the ones missed lately,
  ställda säkerheter and eventualförpliktelser with today's note texts, and the group structure."""
  op, today = operation_context(ctx), today_iso_stockholm()
  listed = await agreements.list_agreements(op, {}, today)
  due = await agreements.list_obligations(op, {"from": add_days_iso(today, -45), "to": add_days_iso(today, 90)}, today)
  given = await securities.list_securities(op, balance_date=today)
  links = await group_links.list_group_links(op)
  for outcome in (listed, due, given, links):
    if not outcome.ok:
      return outcome_response(outcome, ctx)
    if outcome.dry_run:
      raise RuntimeError("commitments read without data")
  upcoming = [row for row in due.data["obligations"] if row["status"] == "missed" or (row["status"] == "expected" and row["due_on"] >= today)]
  return data_response(
    {
      "today": today,
      "agreements": listed.data["agreements"],
      "upcoming_payments": upcoming,
      "securities": given.data["securities"],
      "note_texts": given.data["note_texts"],
      "group_links": links.data["group_links"],
      "group_structure_applies": links.data["applies"],
    }
  )


@router.post("/commitments/agreements", summary="Register an agreement by hand", status_code=201, response_model=None)
@with_route_context("commitments.agreements.create", require_write=True)
async def create_agreement(request: Request, ctx: RouteContext) -> Response:
  """Its expected payments and its dates in Viktiga datum are written with it."""
  body = await read_body(request, CreateAgreementBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await agreements.create_agreement(operation_context(ctx), body, dry_run=False), ctx, status_code=201)


@router.patch("/commitments/agreements/{agreement_id}", summary="Change a manual agreement", response_model=None)
@with_route_context("commitments.agreements.update", require_write=True)
async def update_agreement(request: Request, ctx: RouteContext, agreement_id: str) -> Response:
  """Its payments and dates follow."""
  body = await read_body(request, UpdateAgreementBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await agreements.update_agreement(operation_context(ctx), agreement_id, body, dry_run=False), ctx)


@router.post("/commitments/agreements/{agreement_id}/end", summary="End a manual agreement", response_model=None)
@with_route_context("commitments.agreements.end", require_write=True)
async def end_agreement(request: Request, ctx: RouteContext, agreement_id: str) -> Response:
  """Default today."""
  body = await read_body(request, EndAgreementBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await agreements.end_agreement(operation_context(ctx), agreement_id, body, dry_run=False), ctx)


@router.post("/commitments/group-links", summary="Register a parent, subsidiary or associate", status_code=201, response_model=None)
@with_route_context("commitments.group-links.create", require_write=True)
async def create_group_link(request: Request, ctx: RouteContext) -> Response:
  body = await read_body(request, CreateGroupLinkBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await group_links.create_group_link(operation_context(ctx), body, dry_run=False), ctx, status_code=201)


@router.patch("/commitments/group-links/{group_link_id}", summary="Change a group link, or end it with valid_to", response_model=None)
@with_route_context("commitments.group-links.update", require_write=True)
async def update_group_link(request: Request, ctx: RouteContext, group_link_id: str) -> Response:
  body = await read_body(request, UpdateGroupLinkBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await group_links.update_group_link(operation_context(ctx), group_link_id, body, dry_run=False), ctx)


@router.post("/commitments/securities", summary="Register a ställd säkerhet or an eventualförpliktelse", status_code=201, response_model=None)
@with_route_context("commitments.securities.create", require_write=True)
async def create_security(request: Request, ctx: RouteContext) -> Response:
  body = await read_body(request, CreateSecurityBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await securities.create_security(operation_context(ctx), body, dry_run=False), ctx, status_code=201)


@router.patch("/commitments/securities/{security_id}", summary="Change a security, or release it with valid_to", response_model=None)
@with_route_context("commitments.securities.update", require_write=True)
async def update_security(request: Request, ctx: RouteContext, security_id: str) -> Response:
  body = await read_body(request, UpdateSecurityBody)
  if isinstance(body, Response):
    return body
  return outcome_response(await securities.update_security(operation_context(ctx), security_id, body, dry_run=False), ctx)
