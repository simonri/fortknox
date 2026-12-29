"""The complete archive's download link (Fortknox-only, no routes.csv row).

Accounted's archive dialog hands the archive route's own URL to the browser's download manager, which sends the
session cookie. This API takes a bearer token, which a plain download cannot carry, so the dialog asks for a link first:

POST /reports/archive-download   {url}: a link to that archive URL, for the signed-in member of the active company
GET  /reports/archive-download   ?target, ?token: the archive itself, streamed

The token is signed over the member, the company and the exact archive URL, and starts a download for LINK_TTL_SECONDS. The
download runs the archive route's own handler as that member, so the role checks are the route's, made when it starts.
"""

import re
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping import documents_bucket
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db import DBContext, set_session_context
from api.common.errors import error_response, error_response_from_code
from api.common.http import private_no_store
from api.common.route_context import RouteContext, unauthorized_response, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, max_len
from api.companies.scoping import clear_scope, scope_session
from api.models.user import User
from api.postgres import DBSession
from api.reports.archive_endpoints import get_full_archive
from api.reports.endpoints import router

__all__ = ["router"]

LINK_PATH = "/reports/archive-download"
LINK_TTL_SECONDS = 60
FULL_ARCHIVE_PATH = "/reports/full-archive"
_RESET_ARCHIVE_PATH = re.compile(r"/company/([0-9a-f-]{36})/migration-reset/archive")
_TOKEN_OP = "archive"


class ArchiveDownloadSchema(ZodModel):
  url: Annotated[ZString, max_len(500)]


def _is_archive_url(url: str) -> bool:
  parts = urlsplit(url)
  if parts.scheme or parts.netloc or parts.fragment:
    return False
  return parts.path == FULL_ARCHIVE_PATH or _RESET_ARCHIVE_PATH.fullmatch(parts.path) is not None


@router.post(LINK_PATH, summary="A short-lived link that downloads an archive without the bearer token", response_model=None)
@with_route_context("report.archive_download.link")
async def create_archive_download(request: Request, ctx: RouteContext) -> Response:
  try:
    body = await validate_body(request, ArchiveDownloadSchema, log=ctx.log, operation="report.archive_download.link")
  except ValidationFailed as failed:
    return private_no_store(failed.response)
  if not _is_archive_url(body.url):
    return private_no_store(error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id))
  target = f"{ctx.user.id}/{ctx.company_id}{body.url}"
  token = documents_bucket.sign_object_token(_TOKEN_OP, target, int(time.time()) + LINK_TTL_SECONDS)
  if token is None:
    ctx.log.error("archive download link not signed: no signing secret")
    return private_no_store(error_response_from_code("INTERNAL_ERROR", ctx.log, request_id=ctx.request_id))
  return private_no_store(JSONResponse({"data": {"url": f"{LINK_PATH}?{urlencode({'target': target, 'token': token})}"}}))


@router.get(LINK_PATH, include_in_schema=False)
async def download_archive(request: Request, session: DBSession) -> Response:
  target, token = request.query_params.get("target"), request.query_params.get("token")
  if not target or not token or not documents_bucket.verify_object_token(token, _TOKEN_OP, target):
    return private_no_store(unauthorized_response())
  user_id, company_id, url = UUID(target[:36]), UUID(target[37:73]), target[73:]
  user = await session.get(User, user_id)
  if user is None:
    return private_no_store(unauthorized_response())

  request_id = f"req_{uuid4()}"
  log = structlog.get_logger("api/report.archive_download").bind(
    requestId=request_id, operation="report.archive_download", userId=str(user_id), companyId=str(company_id)
  )
  ctx = RouteContext(request_id=request_id, log=log, user=user, session=session, company_id=company_id)
  parts = urlsplit(url)
  archive_request = Request({**request.scope, "path": parts.path, "raw_path": parts.path.encode(), "query_string": parts.query.encode()})

  await set_session_context(session, DBContext(user_id=user_id, company_id=company_id, actor_type="user"))
  scope_session(session, company_id)
  try:
    response = await run_with_actor(CommitActor(type="user", user_id=user_id), lambda: _archive(archive_request, ctx, parts.path))
  except Exception as error:
    return private_no_store(error_response(error, log, request_id=request_id))
  finally:
    clear_scope(session)
  response.headers["X-Request-Id"] = request_id
  return response


async def _archive(request: Request, ctx: RouteContext, path: str) -> Response:
  reset = _RESET_ARCHIVE_PATH.fullmatch(path)
  if reset is None:
    return await _handler(get_full_archive)(request=request, ctx=ctx)
  # Imported here: api.companies.endpoints imports this package's archive writer.
  from api.companies.endpoints import migration_reset_archive

  return await _handler(migration_reset_archive)(request=request, ctx=ctx, id=reset.group(1))


def _handler(endpoint: Any) -> Callable[..., Awaitable[Response]]:
  """The route's own handler, which with_route_context wraps with the bearer sign-in the link stands in for."""
  return endpoint.__wrapped__
