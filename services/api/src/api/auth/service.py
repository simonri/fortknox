"""Auth services other modules call: the write and admin guards (port of src/lib/auth/require-write.ts), the cron
reporting (api.auth.cron, re-exported), and the stubs auth.api.03 still owns (PLAN 4.10)."""

from dataclasses import dataclass
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.cron import (
  CRON_REPORT_FAILURE_THRESHOLD,
  CRON_REPORT_THROTTLE_MS,
  MAX_TRACKED_CRON_KEYS,
  report_cron_failure,
  report_cron_success,
  reset_cron_reporting_state,
  should_report_cron_failure,
  verify_cron_secret,
)
from api.auth.email_change import unlink_old_address_identities
from api.common.errors import error_response_from_code
from api.common.port_stub import PortStub
from api.logging import Logger

__all__ = [
  "CRON_REPORT_FAILURE_THRESHOLD",
  "CRON_REPORT_THROTTLE_MS",
  "MAX_TRACKED_CRON_KEYS",
  "CompanyRoleResult",
  "WritePermissionResult",
  "company_admin_required_response",
  "get_company_role",
  "is_company_admin",
  "proxy_csp_headers",
  "report_cron_failure",
  "report_cron_success",
  "require_write_permission",
  "reset_cron_reporting_state",
  "should_report_cron_failure",
  "unlink_old_address_identities",
  "verify_cron_secret",
]


@dataclass(frozen=True, slots=True)
class WritePermissionResult:
  ok: bool
  response: JSONResponse | None = None


@dataclass(frozen=True, slots=True)
class CompanyRoleResult:
  ok: bool
  role: str | None = None
  company_id: UUID | None = None
  response: JSONResponse | None = None


async def _select_role(session: AsyncSession, company_id: UUID, user_id: UUID) -> str | None:
  return (
    await session.execute(
      text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"),
      {"c": company_id, "u": user_id},
    )
  ).scalar_one_or_none()


async def _active_company(session: AsyncSession, user_id: UUID) -> UUID | None:
  from api.companies import service as companies_service

  return await companies_service.get_active_company_id(session, user_id)


async def require_write_permission(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> WritePermissionResult:
  """403 for a viewer (or no membership) in the active company; owner, admin and member pass. `company_id` and
  `role` are facts the caller already established for this request (a dedupe, not a trust boundary)."""
  company = company_id if company_id is not None else await _active_company(session, user_id)
  if company is None:
    return WritePermissionResult(ok=False, response=JSONResponse({"error": "Inget aktivt företag."}, status_code=403))

  resolved = role if role is not None else await _select_role(session, company, user_id)
  if not resolved or resolved == "viewer":
    return WritePermissionResult(ok=False, response=JSONResponse({"error": "Du har endast läsbehörighet i detta företag."}, status_code=403))
  return WritePermissionResult(ok=True)


async def is_company_admin(session: AsyncSession, company_id: UUID) -> bool:
  """public.user_is_company_admin(company_id) for the session's user (app.user_id): the same predicate the admin-only
  writes use, never a second definition. Raises when it cannot be evaluated; a null answer fails closed."""
  answer = (await session.execute(text("SELECT public.user_is_company_admin(:c)"), {"c": company_id})).scalar_one_or_none()
  return answer is True


def company_admin_required_response(log: Logger, request_id: str) -> JSONResponse:
  """The canonical 403 FORBIDDEN for an owner/admin-only action."""
  return error_response_from_code(
    "FORBIDDEN",
    log,
    request_id=request_id,
    message_sv="Bara företagets ägare eller en administratör kan göra det här.",
    message_en="Only the company owner or an administrator can do this.",
    details={"required_roles": ["owner", "admin"]},
  )


async def get_company_role(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None) -> CompanyRoleResult:
  """The caller's role in the active company without blocking viewers."""
  company = company_id if company_id is not None else await _active_company(session, user_id)
  if company is None:
    return CompanyRoleResult(ok=False, response=JSONResponse({"error": "Inget aktivt företag."}, status_code=403))
  role = await _select_role(session, company, user_id)
  if not role:
    return CompanyRoleResult(ok=False, response=JSONResponse({"error": "Du har ingen roll i detta företag."}, status_code=403))
  return CompanyRoleResult(ok=True, role=role, company_id=company)


def proxy_csp_headers(pathname: str, request_headers: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
  """The CSP half of Accounted's edge proxy (src/proxy.ts, auth.api.03): for a path the proxy owns
  (api.common.security.csp.proxy_owns_content_security_policy) a fresh nonce policy on the response and the same policy
  and nonce forwarded upstream, overwriting any the client sent; nothing for the document routes the static header
  rules cover. Returns (response headers, forwarded request headers). Tested by src/__tests__/proxy.test.ts (chunk
  auth.api.01)."""
  raise PortStub("src/proxy.ts:proxy")
