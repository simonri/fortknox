# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""Sharing instructions with every company (ports of src/app/api/community/** except the sync cron, api.agent.jobs):

GET  /community/approved                    public: what the website may show
GET  /community/submissions                 the review queue
POST /community/submissions/{id}/approve    approve a submission's exact file as it is opened as a pull request
POST /community/submissions/{id}/send-back  private again, with a reason
POST /community/items/{slug}/approve        publish a merged text to every company's AI

All but the first are for the reviewers only (api.agent.skills.reviewers); everyone else gets 404.
"""

import re
from typing import Annotated

from fastapi import Depends, Request
from pydantic import ConfigDict
from starlette.responses import JSONResponse, Response

from api.agent.router import router
from api.agent.skills import agents, community_review
from api.agent.skills.community_approved import load_approved_community_items
from api.agent.skills.reviewers import reviewer_access_error
from api.auth.schemas import UserInfo
from api.common.errors import error_response
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.invariants.uuid import is_uuid
from api.common.js_json import to_js_value
from api.common.logger import create_logger
from api.common.route_context import RouteContext, request_user, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, max_len, min_len, regex, trim
from api.postgres import DBSession
from api.public_v1.security_headers import with_public_security_headers

log = create_logger("community.approved")

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")

type Account = Annotated[UserInfo | None, Depends(request_user)]


class SendBackBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  reason: Annotated[ZString, trim(), min_len(3), max_len(500)]


class ApproveItemBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  sha: Annotated[ZString, regex(r"^[0-9a-f]{64}$")]


def _failure(status: int, code: str, message: str, message_en: str) -> JSONResponse:
  return JSONResponse({"error": {"code": code, "message": message, "message_en": message_en}}, status_code=status)


def _not_found() -> JSONResponse:
  return _failure(404, "NOT_FOUND", "Hittades inte.", "Not found.")


def _invalid_id() -> JSONResponse:
  return _failure(400, "VALIDATION_ERROR", "Ogiltigt id.", "Invalid id.")


@router.get("/community/approved", summary="The community instructions the website may show", response_model=None)
async def approved_community_items(session: DBSession) -> Response:
  """No login: names and hashes of files that are already public, and whether sharing is open. The website lists a folder only
  when its SKILL.md hashes to `sha`. Cached for five minutes, so traffic on it does not reach the database."""
  try:
    items = await load_approved_community_items(session) if agents.COMMUNITY_OPEN else []
  except Exception as err:
    # A failed read must never be cached as "nothing is approved".
    response = error_response(err, log)
    response.headers["Cache-Control"] = "no-store"
    return response
  return JSONResponse(
    {"data": {"sharing_open": agents.COMMUNITY_OPEN, "items": items}},
    headers=with_public_security_headers({"Cache-Control": "public, max-age=300, s-maxage=300"}),
  )


@router.get("/community/submissions", summary="What waits for community review", response_model=None)
@with_route_context("community.submissions.list")
async def list_submissions(ctx: RouteContext, info: Account) -> Response:
  """Items shared from the app, merged texts waiting for approval, and withdrawn texts still in the repository."""
  denied = await reviewer_access_error(ctx.user.id, info)
  if denied:
    return denied
  data = {
    "submissions": await community_review.load_submissions_for_review(ctx.session),
    "pending": await community_review.load_pending_items(ctx.session),
    "withdrawn": await community_review.load_withdrawn_items(ctx.session),
  }
  return JSONResponse({"data": to_js_value(data)}, headers=PRIVATE_NO_STORE_HEADERS)


@router.post("/community/submissions/{id}/approve", summary="Approve a shared instruction", response_model=None)
@with_route_context("community.submissions.approve")
async def approve_submission(ctx: RouteContext, info: Account, id: str) -> Response:
  """Once merged unchanged, the sync publishes it."""
  denied = await reviewer_access_error(ctx.user.id, info)
  if denied:
    return denied
  if not is_uuid(id):
    return _invalid_id()
  if not await community_review.approve_submission(ctx.session, id):
    return _not_found()
  return JSONResponse({"data": {"id": id}})


@router.post("/community/submissions/{id}/send-back", summary="Send a shared instruction back", response_model=None)
@with_route_context("community.submissions.send_back")
async def send_back_submission(request: Request, ctx: RouteContext, info: Account, id: str) -> Response:
  denied = await reviewer_access_error(ctx.user.id, info)
  if denied:
    return denied
  if not is_uuid(id):
    return _invalid_id()
  try:
    body = await validate_body(request, SendBackBody, log=ctx.log, operation="community.submissions.send_back")
  except ValidationFailed as failed:
    return failed.response
  if not await community_review.send_back_submission(ctx.session, id, body.reason):
    return _not_found()
  return JSONResponse({"data": {"id": id}})


@router.post("/community/items/{slug}/approve", summary="Publish a merged community instruction", response_model=None)
@with_route_context("community.items.approve")
async def approve_item(request: Request, ctx: RouteContext, info: Account, slug: str) -> Response:
  """Only while it is still the text the reviewer read (`sha`)."""
  denied = await reviewer_access_error(ctx.user.id, info)
  if denied:
    return denied
  if not _SLUG.fullmatch(slug):
    return _failure(400, "VALIDATION_ERROR", "Ogiltigt namn.", "Invalid name.")
  try:
    body = await validate_body(request, ApproveItemBody, log=ctx.log, operation="community.items.approve")
  except ValidationFailed as failed:
    return failed.response
  if not await community_review.approve_pending_item(ctx.session, slug, body.sha):
    return _failure(
      409,
      "CONFLICT",
      "Texten har ändrats eller är redan publicerad. Ladda om.",
      "The text changed or is already published. Reload.",
    )
  return JSONResponse({"data": {"slug": slug}})
