"""The deleted companies whose full archive the person can still download (ports of
src/app/api/account/deleted-companies/route.ts and src/app/api/account/deleted-companies/[id]/archive/route.ts).

Terms 9.3 and 9.4: for 18 months after a company is deleted, its owners and admins can download its full archive
(SIE4, reports, verifikationer, underlag, registers, behandlingshistorik), read only. The card on Säkerhet reads the
list.

Person-scoped, not company-scoped: a person whose last company was deleted has no company context (the gate lets
/api/account/ through for them), so both routes use require_auth, which still enforces MFA on hosted. The company id
of the archive comes from the path, so access is checked here and only here: an owner or admin membership of a
company that is deleted and whose window is open. Anything else is 404, so the route says nothing about companies
the person never belonged to; a closed window is 410. The deleted company can never be the active company, so the
reads bypass the tenancy scope as Accounted's service client bypassed RLS; tenancy's deleted_company_export checks
the membership itself.
"""

import re
from collections.abc import AsyncIterator
from dataclasses import asdict
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from api.auth.require_auth import OptionalUserInfo, require_auth
from api.common.content_disposition import content_disposition
from api.common.dates import today_iso_stockholm
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS, private_no_store
from api.companies import deleted_company_export
from api.postgres import DBSession
from api.reports import full_archive_export

router = APIRouter(tags=["account"])

list_log = structlog.get_logger("api/account/deleted-companies")
archive_log = structlog.get_logger("api/account/deleted-companies/archive")

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


@router.get("/account/deleted-companies", summary="The deleted companies whose archive the caller can still download")
async def list_deleted_companies(session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None

  try:
    async with session.begin_nested():
      companies = await deleted_company_export.list_deleted_company_exports(session, auth.user.id)
  except Exception as e:
    return error_response(e, list_log)
  return JSONResponse({"data": companies}, headers=PRIVATE_NO_STORE_HEADERS)


@router.get("/account/deleted-companies/{company_id}/archive", summary="The full archive of a deleted company", response_model=None)
async def deleted_company_archive(company_id: str, request: Request, session: DBSession, info: OptionalUserInfo) -> Response:
  """`?estimate=1` answers the size estimate instead. The ZIP streams as it is written, so years of underlag take
  minutes, not memory."""
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None
  user_id = auth.user.id

  if not UUID_RE.match(company_id):
    return private_no_store(error_response_from_code("NOT_FOUND", archive_log, reason="company id is not a uuid"))
  company = UUID(company_id)

  try:
    async with session.begin_nested():
      access = await deleted_company_export.authorize_deleted_company_export(session, user_id, company)
  except Exception as e:
    return private_no_store(error_response(e, archive_log))
  if not access.ok:
    if access.reason == "window_closed":
      return private_no_store(
        error_response_from_code(
          "DELETED_COMPANY_EXPORT_CLOSED",
          archive_log,
          reason=f"export window ended {access.export_until}",
          details={"export_until": access.export_until},
        )
      )
    archive_log.warning("deleted company archive denied", userId=str(user_id), companyId=company_id)
    return private_no_store(error_response_from_code("NOT_FOUND", archive_log, reason="no deleted company to export"))

  if request.query_params.get("estimate") == "1":
    try:
      estimate = await full_archive_export.estimate_archive_size(session, company, "all")
    except Exception as e:
      archive_log.error("deleted company archive estimate failed", error=repr(e), userId=str(user_id), companyId=company_id)
      return private_no_store(error_response_from_code("INTERNAL_ERROR", archive_log))
    return JSONResponse({"data": asdict(estimate)}, headers=PRIVATE_NO_STORE_HEADERS)

  filename = f"arkiv_raderat_{company_id}_{today_iso_stockholm().replace('-', '')}.zip"
  log_context = {
    "userId": str(user_id),
    "companyId": company_id,
    "filename": filename,
    "exportUntil": access.company["exportUntil"] if access.company else None,
  }
  archive_log.info("deleted company archive requested", **log_context)

  archive = full_archive_export.stream_full_archive(session, company, scope="all", include_documents=True)
  return StreamingResponse(
    _logged(archive, log_context),
    status_code=200,
    headers={"Content-Type": "application/zip", "Content-Disposition": content_disposition("attachment", filename), "Cache-Control": "private, no-store"},
  )


async def _logged(chunks: AsyncIterator[bytes], log_context: dict[str, object]) -> AsyncIterator[bytes]:
  """streamedBody's hooks: one line when the last byte went out, when the source failed part way (the response is
  cut off and the client sees a failed download) and when the client went away before the end."""
  sent = 0
  try:
    async for chunk in chunks:
      sent += len(chunk)
      yield chunk
  except GeneratorExit:
    archive_log.info("deleted company archive download cancelled", **log_context, bytesSent=sent)
    raise
  except Exception as e:
    archive_log.error("deleted company archive generation failed", error=repr(e), **log_context, bytesSent=sent)
    raise
  archive_log.info("deleted company archive generated", **log_context, sizeBytes=sent)
