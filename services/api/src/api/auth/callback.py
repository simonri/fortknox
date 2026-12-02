"""POST /auth/callback: the post-login step the web app's /auth/callback page calls (port of
src/app/(auth)/auth/callback/route.ts; DECISIONS 2026-11-16).

Accounted's callback was a GoTrue route: it exchanged the PKCE code or verified the token_hash itself, then ran the
post-login rules and redirected. In Fortknox Auth0 Universal Login takes the sign-in, so the web page completes the
Auth0 redirect (the SDK's code exchange) and POSTs the callback's query here, with the bearer token when a session
came out of it. This endpoint keeps everything that followed the sign-in and answers where to go and which cookies
to set or clear, which the web page applies:

- the email-change status page (`/auth/email-change?status=partial|done|failed`), both for the API's own
  token_hash links (the DB-held change, api.auth.email_change_request; no session needed, a click from a logged-out
  mailbox counts), spent only by the confirm click the web page's hold-then-click sends (`confirm_click`), and for
  the stock-link shapes (?message= / ?error= / ?code= with flow=email_change);
- pending BankID promotion or revocation (security audit 2026-09);
- has_password for a password reset finished at Auth0 (adopt_provider_password), with `refresh_session` so the
  page re-reads its token;
- recovery and admin invites to /reset-password (an invite token in `next` becomes the pre-auth invite cookie);
- an MFA step-up owed (AAL1 with a verified factor) to /mfa/verify, carrying an MCP OAuth consent resume;
- company-invite redemption from the invite cookie (tenancy's single-use claim), then byrå-team invite acceptance
  (tenancy), the silent personal
  team, and the WL-14 landing (tenancy) or the consent resume;
- a failed sign-in (no session) to /login?error=auth_error&flow=oauth|recovery|signup.

"Authenticated" is the verified bearer token: its absence is the failed exchange or the rejected link.
"""

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.cookie_options import http_only_cookie_options, request_protocol_from_headers, should_use_secure_cookies
from api.auth.email_change_request import EmailChangeStatus, confirm_email_change, pending_email_change
from api.auth.identity import IdentityUser, identity_provider
from api.auth.invite_tokens import hash_invite_token
from api.auth.invite_ttl import INVITE_TTL_SECONDS
from api.auth.require_auth import OptionalUserInfo, has_verified_factor
from api.auth.safe_return_to import safe_return_to
from api.auth.schemas import UserInfo
from api.common.zod import ZodModel, ZString
from api.companies import service as companies_service
from api.companies.pending_invites import redeem_company_invitation
from api.models.user import User
from api.postgres import DBSession
from api.users.account import account_email
from api.users.service import user_service

log = structlog.get_logger("auth/callback")

router = APIRouter(tags=["auth"])

INVITE_COOKIE_NAME = "gnubok-invite-token"
COMPANY_COOKIE_NAME = "gnubok-company-id"
_INVITE_IN_NEXT = re.compile(r"^/invite/([A-Za-z0-9_-]+)$")


class CallbackBody(ZodModel):
  """The web callback's query (and the invite cookie it holds). All optional, as searchParams.get was."""

  code: ZString | None = None
  token_hash: ZString | None = None
  type: ZString | None = None
  next: ZString | None = None
  flow: ZString | None = None
  error: ZString | None = None
  error_code: ZString | None = None
  message: ZString | None = None
  invite_token: ZString | None = None
  # The host the browser addressed (the web origin's host), for the WL-14 landing rule.
  host: ZString | None = None
  # The confirm click from /auth/confirm (apps/web lib/auth/confirm-link.ts): the page opened from an emailed link
  # only held its token_hash, and this request carries the held token (token_hash; none when it is gone).
  confirm_click: bool | None = None


@dataclass
class CallbackResult:
  redirect: str
  set_cookies: list[dict[str, Any]] = field(default_factory=list)
  delete_cookies: list[str] = field(default_factory=list)
  # The account's app_metadata changed under this session (adopt_provider_password): the web page fetches a fresh
  # access token before it navigates, so the claims it reads (has_password) are the new ones.
  refresh_session: bool = False

  def response(self) -> JSONResponse:
    return JSONResponse(
      {"redirect": self.redirect, "set_cookies": self.set_cookies, "delete_cookies": self.delete_cookies, "refresh_session": self.refresh_session}
    )


def oauth_resume_path(next_value: str) -> str | None:
  """The one `next` honoured for a fresh session: the MCP OAuth consent page, same-origin only."""
  safe = safe_return_to(next_value, "/")
  return safe if safe.startswith("/api/mcp-oauth/authorize?") else None


def has_foreign_credential(user: IdentityUser) -> bool:
  """A non-email identity (Google), a password the user set themselves (has_password, POST /account/password), or a
  password reset through the identity provider (Auth0's last_password_reset, which a reset ticket stamps without
  passing /account/password): somebody proved the address by other means than the BankID signup's confirmation."""
  if any(identity.provider != "email" for identity in user.identities):
    return True
  if user.last_password_reset:
    return True
  return user.app_metadata.get("has_password") is True


async def adopt_provider_password(session: AsyncSession, user_id: uuid.UUID, sub: str) -> bool:
  """has_password for a password set at the identity provider (DECISIONS 2026-11-16 auth gate).

  Accounted's /reset-password saved the new password through POST /account/password, which flips has_password
  (app_metadata and users.has_password): the unlock path for a BankID-only user who enrolled MFA and got locked out.
  In Fortknox the reset finishes on Auth0's password-change ticket page, which never calls the API, so the first
  sign-in after it does the flip: a provider account with `last_password_reset` (the stamp a ticket leaves, as
  has_foreign_credential reads it) and has_password not yet true gets both flags, as POST /account/password writes
  them. Called only for a token whose has_password is false (the BankID-only state). Returns True when the
  provider's has_password is true afterwards (flipped now, or already flipped and the token is stale), so the web
  page refreshes its token. Failures are logged and never block the sign-in; the next one retries."""
  try:
    provider = identity_provider()
    current = await provider.get_user(sub)
    if current is None:
      return False
    if current.app_metadata.get("has_password") is True:
      flipped_before = True
    elif current.last_password_reset:
      flipped_before = False
      await provider.update_user(sub, app_metadata={**current.app_metadata, "has_password": True})
    else:
      return False
    async with session.begin_nested():
      await session.execute(text("UPDATE users SET has_password = true WHERE id = :u AND has_password IS DISTINCT FROM true"), {"u": user_id})
    if not flipped_before:
      log.info("[auth/callback] has_password set after a provider password reset", userId=str(user_id))
    return True
  except Exception as e:
    log.error("[auth/callback] has_password adoption failed", error=repr(e))  # noqa: TRY400 - logged, never blocks the sign-in
    return False


async def _promote_pending(session: AsyncSession, user_id: uuid.UUID) -> None:
  await session.execute(
    text("UPDATE bankid_identities SET email_verified_at = :now WHERE user_id = :u AND email_verified_at IS NULL"),
    {"now": datetime.now(UTC), "u": user_id},
  )


async def _revoke_pending(session: AsyncSession, user_id: uuid.UUID) -> None:
  await session.execute(text("DELETE FROM bankid_identities WHERE user_id = :u AND email_verified_at IS NULL"), {"u": user_id})


async def reconcile_pending_bankid_identity(session: AsyncSession, user_id: uuid.UUID, sub: str, *, link_type: str | None = None) -> None:
  """Pending BankID identities (security audit 2026-09, account pre-hijacking; DECISIONS 2026-11-16).

  A BankID signup leaves the typed address unverified, a bankid_identities row with email_verified_at NULL and
  app_metadata.bankid_pending. Accounted promoted it on the confirmation link's click (verifyOtp signed the clicker
  in). Under Auth0 the address is proven by the provider (email_verified), and the decision reads the provider's
  fresh copy of the account, never the client's link type:

  - nothing left pending, or the account adopted through another credential (has_foreign_credential: a Google
    identity, a password the user set, a password reset at the provider), or a recovery link (link_type, the one
    client value honoured, because it can only revoke): the unverified link and the flag are dropped;
  - else the address verified at the provider: the identity is promoted (email_verified_at, bankid_linked);
  - else (not verified yet): nothing changes.

  The callers gate on the bankid_pending flag. Failures are logged and never block the caller: a pending identity
  simply stays pending, the safe state."""
  try:
    pending = (await session.execute(text("SELECT id FROM bankid_identities WHERE user_id = :u AND email_verified_at IS NULL"), {"u": user_id})).one_or_none()

    provider = identity_provider()
    current = await provider.get_user(sub)
    if current is None:
      log.error("[auth/callback] pending BankID user lookup failed")
      return
    prior = dict(current.app_metadata)

    if pending is None or link_type == "recovery" or has_foreign_credential(current):
      if pending is not None:
        try:
          async with session.begin_nested():
            await _revoke_pending(session, user_id)
        except Exception as e:
          log.error("[auth/callback] pending BankID revoke failed", error=repr(e))  # noqa: TRY400 - the TS console.error
          return
        log.warning("[auth/callback] pending BankID identity revoked: account adopted through another credential", userId=str(user_id), type=link_type)
      await provider.update_user(sub, app_metadata={**prior, "bankid_pending": None})
      return

    if not current.email_verified:
      # The confirmation has not been followed yet: the identity stays pending.
      return

    try:
      async with session.begin_nested():
        await _promote_pending(session, user_id)
    except Exception as e:
      log.error("[auth/callback] pending BankID promotion failed", error=repr(e))  # noqa: TRY400 - the TS console.error
      return
    await provider.update_user(sub, app_metadata={**prior, "bankid_linked": True, "bankid_pending": None})
  except Exception as e:
    log.error("[auth/callback] pending BankID reconciliation failed", error=repr(e))  # noqa: TRY400 - the TS console.error


async def resolve_stock_email_change_status(session: AsyncSession, body: CallbackBody, user: User | None) -> EmailChangeStatus:
  """A stock-shaped email-change landing: ?error= dead, ?message= half done, ?code= complete; otherwise the pending
  state of the signed-in user decides, and with no session nothing can be read."""
  if body.error or body.error_code:
    return "failed"
  if body.message:
    return "partial"
  if body.code:
    return "done"
  if user is None:
    return "failed"
  return "partial" if (await pending_email_change(session, user.id)).email else "done"


async def _signed_in_user(session: AsyncSession, info: UserInfo | None) -> User | None:
  if info is None or await user_service.is_anonymized_sub(session, info.sub):
    return None
  return await user_service.get_or_create_by_sub(session, info.sub, info.email, email_verified=info.email_verified)


async def _accept_company_invite(session: AsyncSession, user: User, email: str | None, invite_token: str) -> str | None:
  """The company invitation behind the invite cookie, redeemed when pending, unexpired and addressed to the user:
  the same single-use claim as POST /team/accept (tenancy's redeem_company_invitation), where an existing membership
  fulfils the invitation too, then the active company. Returns the company id, or None when nothing was joined (a
  lost claim or a failed insert created nothing, and the cookie survives for the /onboarding retry)."""
  invite = (
    await session.execute(
      text("SELECT id, company_id, email, role, status, expires_at FROM company_invitations WHERE token_hash = :h"),
      {"h": hash_invite_token(invite_token)},
    )
  ).one_or_none()
  if invite is None or invite.status != "pending" or invite.expires_at <= datetime.now(UTC) or (email or "").lower() != invite.email.lower():
    return None
  redeemed = await redeem_company_invitation(session, user.id, invite)
  if redeemed not in ("accepted", "already_member"):
    return None
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
          ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
        """),
        {"u": user.id, "c": invite.company_id},
      )
  except Exception as e:
    # Non-fatal: the active company falls back to the membership created above.
    log.error("[auth/callback] failed to set active company", error=repr(e))  # noqa: TRY400 - the TS console.error
  return str(invite.company_id)


async def _ensure_silent_team(session: AsyncSession, user: User) -> None:
  has_team = (await session.execute(text("SELECT 1 FROM team_members WHERE user_id = :u LIMIT 1"), {"u": user.id})).first()
  if has_team:
    return
  try:
    async with session.begin_nested():
      team_id = uuid.uuid4()
      await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:t, 'Personal', :u)"), {"t": team_id, "u": user.id})
      await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": user.id})
  except Exception as e:
    # Non-fatal: the dashboard / onboarding path recreates the silent team.
    log.error("[auth/callback] silent team creation failed", error=repr(e))  # noqa: TRY400 - the TS console.error


def _invite_cookie(value: str, request_protocol: str | None) -> dict[str, Any]:
  """Readable by the web auth surfaces (consumeInviteCookie posts it to /team/accept), living exactly as long as the
  invitation it carries (INVITE_TTL_SECONDS): an invitation token bound to the invitee's address, not a session."""
  return {
    "name": INVITE_COOKIE_NAME,
    "value": value,
    "path": "/",
    "http_only": False,
    "secure": should_use_secure_cookies(request_protocol),
    "same_site": "lax",
    "max_age": INVITE_TTL_SECONDS,
  }


async def _signed_in_result(
  session: AsyncSession,
  body: CallbackBody,
  info: UserInfo,
  user: User,
  next_value: str,
  resume_oauth: str | None,
  request_host: str,
  request_protocol: str | None,
) -> CallbackResult:
  """Where a completed sign-in goes: recovery and invite exits, the MFA step-up, invite acceptance, the landing."""
  redirect_path = safe_return_to(next_value, "/")
  invite_consumed = False

  if body.type == "recovery" or next_value == "/reset-password":
    return CallbackResult(redirect="/reset-password")

  if body.type == "invite":
    result = CallbackResult(redirect="/reset-password")
    match = _INVITE_IN_NEXT.match(next_value)
    if match:
      result.set_cookies.append(_invite_cookie(match.group(1), request_protocol))
    return result

  # An MFA step-up owed: AAL1 while a verified factor exists.
  if info.aal != "aal2" and await has_verified_factor(info) is True:
    verify = "/mfa/verify"
    if resume_oauth:
      verify = f"{verify}?{urlencode({'returnTo': resume_oauth})}"
    return CallbackResult(redirect=verify)

  invite_token = body.invite_token
  # The token may carry no email claim (Auth0 adds none by default): the users row, then the identity provider.
  email = await account_email(info, user.email)
  if invite_token:
    try:
      company_id = await _accept_company_invite(session, user, email, invite_token)
    except Exception as e:
      log.error("[auth/callback] invite acceptance failed", error=repr(e))  # noqa: TRY400 - the TS console.error
      company_id = None
    if company_id is not None:
      return CallbackResult(
        redirect="/",
        set_cookies=[{"name": COMPANY_COOKIE_NAME, "value": company_id, **http_only_cookie_options(60 * 60 * 24 * 365, request_protocol)}],
        delete_cookies=[INVITE_COOKIE_NAME],
      )

    # Byrå-team invite: accepted before the silent team and the landing, so the landing sees the membership.
    try:
      outcome = await companies_service.accept_pending_team_invite_by_token(session, user.id, email, invite_token)
      if outcome.status in ("accepted", "already_member"):
        invite_consumed = True
    except Exception as e:
      log.error("[auth/callback] team invite acceptance failed", error=repr(e))  # noqa: TRY400 - the TS console.error

  await _ensure_silent_team(session, user)

  if resume_oauth:
    redirect_path = resume_oauth
  else:
    try:
      redirect_path = await companies_service.resolve_landing_destination(session, user.id, request_host)
    except Exception as e:
      log.error("[auth/callback] landing resolution failed", error=repr(e))  # noqa: TRY400 - the TS console.error
      redirect_path = "/"

  result = CallbackResult(redirect=redirect_path)
  if invite_consumed:
    result.delete_cookies.append(INVITE_COOKIE_NAME)
  return result


async def handle_callback(
  session: AsyncSession, body: CallbackBody, info: UserInfo | None, request_host: str, request_protocol: str | None = None
) -> CallbackResult:
  next_value = body.next if body.next is not None else "/"
  resume_oauth = oauth_resume_path(next_value)
  user = await _signed_in_user(session, info)
  click = body.confirm_click is True

  # Stock-shaped email-change landings (no confirm click): the status page, never the login bounce.
  if not click and body.flow == "email_change":
    status = await resolve_stock_email_change_status(session, body, user)
    return CallbackResult(redirect=f"/auth/email-change?status={status}")

  # The confirm click of an emailed token link. The API's own email-change tokens are spent here: a click from
  # either mailbox, signed in or not; a click whose held token is gone is a dead link, never read from the pending
  # state. Every other token is an identity-provider ticket the browser forwards, so a click reaching the API with
  # another type had its token gone: a rejected link.
  if click and body.type == "email_change":
    status: EmailChangeStatus = await confirm_email_change(session, body.token_hash) if body.token_hash else "failed"
    return CallbackResult(redirect=f"/auth/email-change?status={status}")

  authenticated = not click and user is not None and info is not None

  if authenticated and info is not None and info.app_metadata.get("bankid_pending") is True:
    # Every sign-in of an account with a pending BankID identity settles it, before the recovery and invite exits:
    # the provider's verified address promotes it, another credential revokes it (Auth0 signs nobody in through the
    # confirmation link itself, so this cannot wait for a token_hash).
    assert user is not None
    await reconcile_pending_bankid_identity(session, user.id, info.sub, link_type=body.type)

  if authenticated:
    assert user is not None and info is not None
    refresh_session = False
    if info.app_metadata.get("has_password") is False:
      refresh_session = await adopt_provider_password(session, user.id, info.sub)
    result = await _signed_in_result(session, body, info, user, next_value, resume_oauth, request_host, request_protocol)
    result.refresh_session = refresh_session
    return result

  # Failed: a coarse flow hint so the login page shows the right copy.
  if body.flow == "oauth":
    failed_flow = "oauth"
  elif body.type == "recovery" or next_value == "/reset-password":
    failed_flow = "recovery"
  else:
    failed_flow = "signup"
  return CallbackResult(redirect=f"/login?{urlencode({'error': 'auth_error', 'flow': failed_flow})}")


@router.post("/auth/callback", summary="Post-login step of the web callback (where to land, cookies to set)")
async def auth_callback(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  from api.common.validate import ValidationFailed, validate_body

  try:
    body = await validate_body(request, CallbackBody)
  except ValidationFailed as failed:
    return failed.response
  host = body.host or request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
  # The protocol the browser used, as the head's callback reads it: the proxy's x-forwarded-proto, else the URL's.
  protocol = request_protocol_from_headers(request.headers) or request.url.scheme
  return (await handle_callback(session, body, info, host, protocol)).response()
