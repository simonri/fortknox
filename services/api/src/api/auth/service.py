"""Auth services. Stubs for the parts other modules need before auth.api.02 ports src/lib/auth (PLAN 4.10)."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.logging import Logger


@dataclass(frozen=True, slots=True)
class WritePermissionResult:
  ok: bool
  response: JSONResponse | None = None


async def require_write_permission(session: AsyncSession, user_id: UUID, *, company_id: UUID | None = None, role: str | None = None) -> WritePermissionResult:
  """403 {error: 'Du har endast läsbehörighet i detta företag.'} for a viewer (or no membership) in the active
  company; `company_id`/`role` are facts the caller already established for this request."""
  raise PortStub("src/lib/auth/require-write.ts:requireWritePermission")


async def is_company_admin(session: AsyncSession, company_id: UUID) -> bool:
  """public.user_is_company_admin(company_id) for the session's user; raises when it cannot be evaluated."""
  raise PortStub("src/lib/auth/require-write.ts:isCompanyAdmin")


def company_admin_required_response(log: Logger, request_id: str) -> JSONResponse:
  """The canonical 403 FORBIDDEN for an owner/admin-only action (details.required_roles ['owner', 'admin'])."""
  raise PortStub("src/lib/auth/require-write.ts:companyAdminRequiredResponse")


# src/lib/auth/cron.ts:CRON_REPORT_THROTTLE_MS (stub: value copied verbatim so its test imports; auth owns it).
CRON_REPORT_THROTTLE_MS = 15 * 60 * 1000


def should_report_cron_failure(
  *, consecutive_failures: int, last_report_at: float | None, threshold: int | None = None, throttle_ms: float | None = None, now: float | None = None
) -> bool:
  """Pure predicate: report once the streak reaches the threshold (default 1), at most once per throttle window."""
  raise PortStub("src/lib/auth/cron.ts:shouldReportCronFailure")


def report_cron_success(operation: str, kind: str = "run") -> None:
  """Clear the failure streak of (operation, kind), so the next outage reports at once."""
  raise PortStub("src/lib/auth/cron.ts:reportCronSuccess")


def reset_cron_reporting_state() -> None:
  """Forget every streak and throttle (tests)."""
  raise PortStub("src/lib/auth/cron.ts:resetCronReportingState")


def report_cron_failure(
  operation: str,
  *,
  kind: str = "run",
  status: int | None = None,
  reason: str | None = None,
  error: BaseException | None = None,
  items_total: int | None = None,
  items_failed: int | None = None,
  context: dict[str, object] | None = None,
  now: float | None = None,
) -> None:
  """Report a cron failure to the observability sink (message, or exception when `error` is given) with cron context
  (cron, alert, operation, cronKind, status, reason, consecutiveFailures), PII-redacted, throttled per (operation,
  kind) to one event per CRON_REPORT_THROTTLE_MS, at most MAX_TRACKED_CRON_KEYS keys (oldest evicted); never raises.
  Its test is src/lib/__tests__/cron-reporting.test.ts (platform module, chunk auth.api.01)."""
  raise PortStub("src/lib/auth/cron.ts:reportCronFailure")


def proxy_csp_headers(pathname: str, request_headers: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
  """The CSP half of Accounted's edge proxy (src/proxy.ts, auth.api.03): for a path the proxy owns
  (api.common.security.csp.proxy_owns_content_security_policy) a fresh nonce policy on the response and the same policy
  and nonce forwarded upstream, overwriting any the client sent; nothing for the document routes the static header
  rules cover. Returns (response headers, forwarded request headers). Tested by src/__tests__/proxy.test.ts (chunk
  auth.api.01)."""
  raise PortStub("src/proxy.ts:proxy")


def verify_cron_secret(authorization: str | None, path: str, *, operation: str | None = None, report: bool = True) -> JSONResponse | None:
  """401 unless `Authorization: Bearer <CRON_SECRET>` matches in constant time; each refusal is reported
  (secret_not_configured | missing_authorization | token_mismatch) unless report=False, and a success clears the
  streak. Fortknox crons are Dramatiq actors (PLAN 4.5), so the auth module decides what remains of this check."""
  raise PortStub("src/lib/auth/cron.ts:verifyCronSecret")


async def unlink_old_address_identities(session: AsyncSession, user_id: UUID, old_email: str, new_email: str, *, confirmed: bool) -> None:
  """The security rule of `unlink_old_address_identities` (db_objects: platform, python_service; its trigger was on
  GoTrue's auth.users): when a user's email changes, social identities bound to the old address are unlinked (Auth0
  here), the provider list is recomputed, an email identity for the new address is guaranteed (verified only when the
  user confirmed the change), and the unlink is audit-logged. Tested by src/lib/auth/__tests__/
  unlink-old-address-identities.pg.test.ts (chunk auth.api.01)."""
  raise PortStub("function:unlink_old_address_identities")


def generate_invite_token() -> tuple[str, str]:
  """(token, sha256 hash): a `gnubok_inv_` token; only the hash is stored. auth.api.01 ports it as
  api.auth.invite_tokens.generate_invite_token."""
  raise PortStub("src/lib/auth/invite-tokens.ts:generateInviteToken")


def hash_invite_token(token: str) -> str:
  """The sha256 hex of a raw invite token, for lookup (api.auth.invite_tokens.hash_invite_token)."""
  raise PortStub("src/lib/auth/invite-tokens.ts:hashInviteToken")


def get_invite_expiry() -> datetime:
  """Seven days from now (api.auth.invite_tokens.get_invite_expiry)."""
  raise PortStub("src/lib/auth/invite-tokens.ts:getInviteExpiry")


@dataclass(frozen=True, slots=True)
class ProvisionError:
  code: str | None
  message: str


async def provision_invited_user(email: str, redirect_to: str) -> ProvisionError | None:
  """GoTrue's auth.admin.inviteUserByEmail, for a deployment whose public signup is off: creates the invitee's
  account and mails a set-password link landing on `redirect_to`. The error (code, message) on failure, None on
  success. Fortknox provisions through Auth0."""
  raise PortStub("@supabase/auth-js:auth.admin.inviteUserByEmail")


async def is_email_on_brand_allowlist(session: AsyncSession, brand_id: UUID | str, email: str) -> bool:
  """src/lib/auth/brand-signup-gate.ts isEmailOnBrandAllowlist: the trimmed, lowercased email is on the brand's
  brand_signup_allowlist, read on the caller's session (transaction). Fail-closed: a query error reads as not
  allowlisted (False, never raised)."""
  raise PortStub("src/lib/auth/brand-signup-gate.ts:isEmailOnBrandAllowlist")
