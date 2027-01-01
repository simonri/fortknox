# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The Agentinstruktioner page (ports of src/app/api/skills/**):

GET    /skills        every instruction the company's agents can load, without the bodies; ?slug= answers one with its body
POST   /skills        add a catalogue item, or save an own one, for the company or for its firm
PATCH  /skills/{id}   edit an own item, share it with the community, take the sharing back, or add an AI's draft
DELETE /skills/{id}   remove a private item, with the knowledge chosen for it
GET    /skills/usage  how often each was loaded in the last half year
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Request
from pydantic import ConfigDict
from sqlalchemy.exc import IntegrityError
from starlette.responses import JSONResponse, Response

from api.agent.router import router
from api.agent.skills import agents, catalog, company_skills
from api.agent.skills.community import attach_community_meta
from api.agent.skills.usage import load_skill_usage
from api.agent.skills.validation import (
  AddSkill,
  CatalogSkillBody,
  CreateCompanySkill,
  EditSkill,
  OwnSkillBody,
  SkillChange,
  SubmitSkill,
  UpdateCompanySkill,
  WithdrawSkill,
)
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.invariants.uuid import is_uuid
from api.common.js_error import database_error_fields
from api.common.js_json import to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len
from api.companies.trusted_origin import get_canonical_app_origin
from api.worker import enqueue_job


class SkillsQuery(ZodModel):
  model_config = ConfigDict(extra="forbid")

  slug: Annotated[ZString, min_len(1), max_len(250)] = OMIT


def _failure(status: int, code: str, message: str, message_en: str) -> JSONResponse:
  return JSONResponse({"error": {"code": code, "message": message, "message_en": message_en}}, status_code=status)


def _skill_not_found() -> JSONResponse:
  return _failure(404, "NOT_FOUND", "Skillen hittades inte.", "Skill not found.")


@router.get("/skills", summary="The instructions the company's agents can load", response_model=None)
@with_route_context("skills.list")
async def list_company_skills(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, SkillsQuery, log=ctx.log, operation="skills.list")
  except ValidationFailed as failed:
    return failed.response
  if query.slug:
    skill = await catalog.load_catalog_skill(ctx.session, ctx.company_id, query.slug, include_inactive=True, with_creators=True)
    return JSONResponse({"data": to_js_value(skill)}, headers=PRIVATE_NO_STORE_HEADERS) if skill else _skill_not_found()
  skills = await attach_community_meta(ctx.session, await catalog.load_skill_catalog(ctx.session, ctx.company_id, with_creators=True), ctx.user.id)
  listed = [{key: value for key, value in skill.items() if key != "body"} for skill in skills]
  return JSONResponse({"data": to_js_value(listed)}, headers=PRIVATE_NO_STORE_HEADERS)


@router.post("/skills", summary="Add or save an instruction", status_code=201, response_model=None)
@with_route_context("skills.create", require_write=True)
async def create_company_skill(request: Request, ctx: RouteContext) -> Response:
  try:
    body: CatalogSkillBody | OwnSkillBody = await validate_body(request, CreateCompanySkill, log=ctx.log, operation="skills.create")
  except ValidationFailed as failed:
    return failed.response
  team_id: str | None = None
  if body.scope == "team":
    team_id = await company_skills.company_team(ctx.session, ctx.company_id)
    if team_id is None:
      return _failure(400, "VALIDATION_ERROR", "Företaget tillhör ingen byrå.", "The company has no team.")
    if not await company_skills.administers_team(ctx.session, team_id, ctx.user.id):
      return _failure(403, "FORBIDDEN", "Endast byråns administratörer kan ändra gemensamma skills.", "Only team administrators may change shared skills.")
  values: dict[str, Any]
  if isinstance(body, CatalogSkillBody):
    tier = await company_skills.catalog_atom_tier(ctx.session, body.atom_id)
    if tier is None:
      return _skill_not_found()
    if tier == "horizontal":
      return _failure(400, "VALIDATION_ERROR", "Denna skill är alltid aktiv.", "This skill is always enabled.")
    values = {"atom_id": body.atom_id}
  else:
    values = {"name": body.name, "description": body.description, "body": body.body, "kind": body.item_kind}
  try:
    created = await company_skills.insert_company_skill(ctx.session, company_id=ctx.company_id, team_id=team_id, created_by=ctx.user.id, **values)
  except IntegrityError as err:
    if (database_error_fields(err) or {}).get("code") != "23505":
      raise
    return _failure(409, "CONFLICT", "Skillen är redan tillagd.", "Skill already added.")
  return JSONResponse({"data": created}, status_code=201)


def _refused(row: company_skills.CompanySkillRow, change: SkillChange) -> JSONResponse | None:
  # COMMUNITY_OPEN is the switch for new shares; withdrawing always works.
  if isinstance(change, SubmitSkill) and not agents.COMMUNITY_OPEN:
    return _failure(403, "FORBIDDEN", "Delning till community är inte öppen än.", "Sharing with the community is not open yet.")
  if isinstance(change, AddSkill) and not row["draft"]:
    return _failure(409, "CONFLICT", "Skillen är redan tillagd.", "The skill is already added.")
  if isinstance(change, EditSkill | SubmitSkill) and row["share_status"] != "private":
    return _failure(409, "CONFLICT", "Inskickad text är låst för granskning.", "Submitted content is frozen for review.")
  if isinstance(change, WithdrawSkill) and row["share_status"] == "private":
    return _failure(409, "CONFLICT", "Skillen är inte inskickad.", "The skill is not submitted.")
  return None


def _changes(change: SkillChange) -> dict[str, Any]:
  if isinstance(change, EditSkill):
    return {"name": change.name, "description": change.description, "body": change.body}
  if isinstance(change, SubmitSkill):
    # The author may still say what kind of item it is; frozen with the submission.
    return {
      "share_status": "submitted",
      "author_handle": change.author_handle,
      "share_confirmed_at": datetime.now(UTC),
      **({"kind": change.kind} if change.kind else {}),
    }
  if isinstance(change, AddSkill):
    return {"draft": False}
  # Private again: the database drops the review evidence and hides a published text from every AI. It dropped the reviewer's
  # note only for a signed-in user's own role (guard_company_skill_change), which this connection is not.
  return {"share_status": "private", "review_note": None}


@router.patch("/skills/{id}", summary="Change, share or withdraw an own instruction", response_model=None)
@with_route_context("skills.update", require_write=True)
async def update_company_skill(request: Request, ctx: RouteContext, id: str) -> Response:
  if not is_uuid(id):
    return _failure(400, "VALIDATION_ERROR", "Ogiltigt skill-id.", "Invalid skill ID.")
  try:
    change: SkillChange = await validate_body(request, UpdateCompanySkill, log=ctx.log, operation="skills.update")
  except ValidationFailed as failed:
    return failed.response
  row = await _company_skill(ctx, id)
  if row is None or row["atom_id"]:
    return _failure(404, "NOT_FOUND", "Egen skill hittades inte.", "Own skill not found.")
  refused = _refused(row, change)
  if refused:
    return refused
  updated = await company_skills.update_company_skill(ctx.session, row, _changes(change))
  if updated is None:
    return _failure(409, "CONFLICT", "Skillen ändrades eller behörighet saknas. Ladda om.", "Skill changed or permission is missing. Reload.")
  if isinstance(change, SubmitSkill):
    # The reviewers hear about it once the share is saved. The link is always the canonical app: the request's host is not
    # trusted in an email.
    enqueue_job(
      "agent.notify_community_reviewers",
      title=row["name"] or "",
      handle=change.author_handle,
      kind=change.kind or row["kind"],
      review_url=f"{get_canonical_app_origin()}/skills/granskning",
    )
  return JSONResponse({"data": updated})


@router.delete("/skills/{id}", summary="Remove an instruction", response_model=None)
@with_route_context("skills.delete", require_write=True)
async def delete_company_skill(ctx: RouteContext, id: str) -> Response:
  if not is_uuid(id):
    return _failure(400, "VALIDATION_ERROR", "Ogiltigt skill-id.", "Invalid skill ID.")
  row = await _company_skill(ctx, id)
  if row is None:
    return _skill_not_found()
  if row["share_status"] != "private":
    return _failure(409, "CONFLICT", "Dra tillbaka delningen först.", "Withdraw the sharing first.")
  deleted = await company_skills.delete_company_skill(ctx.session, row)
  if deleted is None:
    return _failure(403, "FORBIDDEN", "Behörighet saknas.", "Permission denied.")
  try:
    await company_skills.delete_knowledge_choices(ctx.session, row)
  except Exception as err:
    # The instruction is gone whatever happens here.
    ctx.log.warning("Knowledge choices of a deleted own flow were left behind", skillId=id, error=str(err))
  return JSONResponse({"data": deleted})


async def _company_skill(ctx: RouteContext, id: str) -> company_skills.CompanySkillRow | None:
  rows = await company_skills.load_company_skill_rows(ctx.session, ctx.company_id)
  return next((row for row in rows if row["id"] == id.lower()), None)


@router.get("/skills/usage", summary="How often each instruction was loaded", response_model=None)
@with_route_context("skills.usage")
async def skill_usage(ctx: RouteContext) -> Response:
  return JSONResponse({"data": await load_skill_usage(ctx.session, ctx.company_id)}, headers=PRIVATE_NO_STORE_HEADERS)
