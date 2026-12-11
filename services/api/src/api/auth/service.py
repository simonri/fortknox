"""Auth services other modules call: the write and admin guards (port of src/lib/auth/require-write.ts), the cron
reporting (api.auth.cron, re-exported), and the CSP half of the edge proxy (src/proxy.ts)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, get_args
from uuid import UUID

import structlog
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.brand_signup_gate import is_email_on_brand_allowlist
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
from api.auth.invite_tokens import generate_invite_token, get_invite_expiry, hash_invite_token
from api.common.errors import error_response_from_code
from api.common.security.csp import (
  CSP_NONCE_HEADER,
  build_content_security_policy,
  csp_origins_from_env,
  generate_csp_nonce,
  proxy_owns_content_security_policy,
)
from api.logging import Logger
from api.settings import Environment, settings

_log = structlog.get_logger("auth/invite-provisioning")
_write_log = structlog.get_logger("auth/require-write")

__all__ = [
  "CRON_REPORT_FAILURE_THRESHOLD",
  "INVITE_GONE_REASONS",
  "INVITE_TOKEN_HEADER",
  "CRON_REPORT_THROTTLE_MS",
  "MAX_TRACKED_CRON_KEYS",
  "CompanyRoleResult",
  "InviteGoneReason",
  "ProvisionError",
  "WritePermissionResult",
  "company_admin_required_response",
  "generate_invite_token",
  "get_company_role",
  "get_invite_expiry",
  "hash_invite_token",
  "is_company_admin",
  "is_email_on_brand_allowlist",
  "provision_invited_user",
  "proxy_csp_headers",
  "report_cron_failure",
  "report_cron_success",
  "require_write_permission",
  "reset_cron_reporting_state",
  "should_report_cron_failure",
  "unlink_old_address_identities",
  "verify_cron_secret",
]


# src/lib/auth/invite-token-header.ts INVITE_TOKEN_HEADER and src/lib/auth/invite-gone.ts INVITE_GONE_REASONS
# (owner-value stubs, RULINGS 1, for tenancy.delta.02's GET /team/accept; pinned by
# tests/tenancy/test_owner_value_stubs.py): the header that carries an invitation's token, never the URL (CASA 2.1.1),
# and why an invitation that is no longer pending is gone.
INVITE_TOKEN_HEADER = "X-Invite-Token"
type InviteGoneReason = Literal["used", "used_other_account", "revoked", "expired"]
INVITE_GONE_REASONS: tuple[InviteGoneReason, ...] = get_args(InviteGoneReason.__value__)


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


# Why a write was refused to a caller who may only read: the role, or what the connection was given.
type ReadOnlyReason = Literal["ROLE_READ_ONLY", "CONNECTION_READ_ONLY"]

READ_ONLY_MESSAGES: dict[str, tuple[str, str]] = {
  "ROLE_READ_ONLY": ("Du har endast läsbehörighet i detta företag.", "You only have read access in this company."),
  "CONNECTION_READ_ONLY": ("Den här anslutningen har endast läsbehörighet i detta företag.", "This connection only has read access in this company."),
}


def read_only_refusal(reason: ReadOnlyReason) -> dict[str, Any]:
  """The refusal of a write to a read-only caller: one code and one shape at every door (session routes, v1 and MCP),
  so a client branches on `error.details.code`. The envelope's code stays FORBIDDEN; each door puts this in its own
  envelope and may add its own facts to the details."""
  message_sv, message_en = READ_ONLY_MESSAGES[reason]
  return {"message_sv": message_sv, "message_en": message_en, "details": {"code": reason}}


def read_only_response(log: Logger | None = None, request_id: str | None = None) -> JSONResponse:
  """The session doors' answer to a read-only caller: read_only_refusal in the dashboard's envelope."""
  return error_response_from_code("FORBIDDEN", log or _write_log, request_id=request_id, **read_only_refusal("ROLE_READ_ONLY"))


async def require_write_permission(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> WritePermissionResult:
  """403 for a viewer (or no membership) in the active company; owner, admin and member pass. `company_id` and
  `role` are facts the caller already established for this request (a dedupe, not a trust boundary)."""
  company = company_id if company_id is not None else await _active_company(session, user_id)
  if company is None:
    return WritePermissionResult(ok=False, response=JSONResponse({"error": "Inget aktivt företag."}, status_code=403))

  resolved = role if role is not None else await _select_role(session, company, user_id)
  if not resolved or resolved == "viewer":
    return WritePermissionResult(ok=False, response=read_only_response())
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


async def get_company_role(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> CompanyRoleResult:
  """The caller's role in the active company without blocking viewers. A known `role` (with its `company_id`, from
  the same request) skips the membership select; None means not known, and the select runs."""
  company = company_id if company_id is not None else await _active_company(session, user_id)
  if company is None:
    return CompanyRoleResult(ok=False, response=JSONResponse({"error": "Inget aktivt företag."}, status_code=403))
  role = role if role is not None else await _select_role(session, company, user_id)
  if not role:
    return CompanyRoleResult(ok=False, response=JSONResponse({"error": "Du har ingen roll i detta företag."}, status_code=403))
  return CompanyRoleResult(ok=True, role=role, company_id=company)


def proxy_csp_headers(pathname: str, request_headers: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
  """The CSP half of Accounted's edge proxy (port of src/proxy.ts prepareContentSecurityPolicy): for a path the proxy
  owns (api.common.security.csp.proxy_owns_content_security_policy) a fresh nonce policy on the response and the same
  policy and nonce forwarded upstream, overwriting any the client sent; nothing for the document routes the static
  header rules cover. Returns (response headers, forwarded request headers)."""
  if not proxy_owns_content_security_policy(pathname):
    return {}, dict(request_headers)

  forwarded = {key: value for key, value in request_headers.items() if key.lower() not in (CSP_NONCE_HEADER, "content-security-policy")}
  nonce = generate_csp_nonce()
  policy = build_content_security_policy(origins=csp_origins_from_env(), nonce=nonce, is_dev=settings.ENV == Environment.development)
  forwarded[CSP_NONCE_HEADER] = nonce
  forwarded["content-security-policy"] = policy
  return {"content-security-policy": policy}, forwarded


@dataclass(frozen=True, slots=True)
class ProvisionError:
  code: str | None
  message: str


# GoTrue's answer when the invite mail could not be sent (the account it had created was rolled back with it).
INVITE_MAIL_FAILED = "Error sending invite email"


async def provision_invited_user(email: str, redirect_to: str) -> ProvisionError | None:
  """GoTrue's auth.admin.inviteUserByEmail(email, { redirectTo }), for a deployment whose public signup is off
  (DECISIONS 2026-11-16 auth gate): creates the invitee's account and mails a set-password link landing on
  `redirect_to`. The error (code, message) on failure, None on success.

  On Auth0: a database-connection account with a random password and the address unverified, then a password-change
  ticket (24 hours, as GoTrue's invite link; it marks the address verified) whose landing is `redirect_to`, mailed by
  the API as every auth mail is: the `invite` template under the origin's brand, linking to the origin's
  /auth/callback with the ticket as token_hash (the web page opens the tenant's ticket page). An address that already
  has an account is `email_exists`; a failed ticket or mail removes the account again, as GoTrue's transaction
  did, and answers GoTrue's `unexpected_failure`."""
  from urllib.parse import parse_qsl, urlsplit

  from api.auth.email_hook import AuthMail, AuthMailError, build_action_url, deliver_auth_mails, resolve_mail_brand, resolve_redirect
  from api.auth.identity import IdentityError, identity_provider
  from api.companies.service import BrandLookupFailedError

  try:
    origin, redirect_url = await resolve_redirect(redirect_to)
    brand = await resolve_mail_brand(origin)
  except (BrandLookupFailedError, AuthMailError):
    return ProvisionError(code="unexpected_failure", message=INVITE_MAIL_FAILED)

  provider = identity_provider()
  try:
    account = await provider.create_user(email)
  except IdentityError as error:
    return ProvisionError(code=error.code, message=error.message)

  try:
    ticket_url = await provider.create_password_reset_ticket(account.sub, result_url=redirect_to if redirect_url is not None else f"{origin}/login")
    ticket = dict(parse_qsl(urlsplit(ticket_url).query)).get("ticket")
    if not ticket:
      raise AuthMailError("password-change ticket without a ticket id")
    await deliver_auth_mails(brand, [AuthMail(to=email, action_type="invite", action_url=build_action_url(origin, redirect_url, ticket, "invite"))])
  except (IdentityError, AuthMailError) as error:
    _log.error("invite provisioning failed; removing the account", error=repr(error))
    try:
      await provider.delete_user(account.sub)
    except Exception as cleanup:
      _log.error("invite provisioning cleanup failed", error=repr(cleanup))
    return ProvisionError(code="unexpected_failure", message=INVITE_MAIL_FAILED)
  return None
