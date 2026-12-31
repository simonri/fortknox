"""A secure login-address change held in the database until both mailboxes confirm (the GoTrue behaviour Accounted's
POST /api/account/email and /auth/callback relied on; DECISIONS 2026-11-16).

GoTrue's updateUser({ email }) with secure email change set auth.users.email_change and two confirmation tokens,
sent `email_change_current` to the old address and `email_change` to the new one, and moved the address only after
both links were clicked. Auth0 changes an address at once, so Fortknox keeps the pending change on `users` (same
column names, token digests only) and applies it in Auth0 after the second confirmation: the address and
email_verified there, users.email, the profile mirror (channels' sync_profile_email), the
byrå teams the new address is allowlisted for, and unlink_old_address_identities for the social identities on the old address.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.email_change import unlink_old_address_identities
from api.auth.email_hook import AuthMail, AuthMailError, build_action_url, parse_url, send_auth_mails
from api.auth.identity import IdentityError, identity_provider
from api.auth.require_auth import factors_include_verified
from api.auth.schemas import UserInfo
from api.mail import service as mail_service
from api.notifications import service as notifications_service

log = structlog.get_logger("auth/email-change")

# How long a confirmation link stays valid (GoTrue's mailer OTP expiry); FRESH_PENDING_MS stays well under it.
EMAIL_CHANGE_TOKEN_TTL = timedelta(hours=24)

# GoTrue's refusal of a credential change below AAL2 for a user with MFA.
AAL2_REQUIRED = "AAL2 session is required to update email or password when MFA is enabled"

type EmailChangeStatus = Literal["partial", "done", "failed"]


@dataclass(frozen=True, slots=True)
class PendingEmailChange:
  email: str | None
  sent_at: datetime | None


def _digest(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


async def pending_email_change(session: AsyncSession, user_id: UUID) -> PendingEmailChange:
  row = (await session.execute(text("SELECT email_change, email_change_sent_at FROM users WHERE id = :u"), {"u": user_id})).one_or_none()
  return PendingEmailChange(email=row.email_change, sent_at=row.email_change_sent_at) if row else PendingEmailChange(None, None)


async def request_email_change(session: AsyncSession, *, user_id: UUID, info: UserInfo, current_email: str | None, new_email: str, origin: str) -> None:
  """GoTrue's updateUser({ email }, { emailRedirectTo: <origin>/auth/callback?flow=email_change }): refuse below AAL2
  for a user with a verified factor and for an address another account holds, then (re)issue both tokens and send
  both confirmation mails. Raises IdentityError in GoTrue's vocabulary; nothing is stored when the mails fail."""
  provider = identity_provider()
  if info.aal != "aal2" and factors_include_verified(await provider.list_factors(info.sub)):
    raise IdentityError(AAL2_REQUIRED, code="insufficient_aal", status=422)

  taken_in_provider = any(u.sub != info.sub for u in await provider.find_users_by_email(new_email))
  taken_here = (
    await session.execute(text("SELECT EXISTS (SELECT 1 FROM users WHERE lower(email) = lower(:e) AND id <> :u)"), {"e": new_email, "u": user_id})
  ).scalar_one()
  if taken_in_provider or taken_here:
    raise IdentityError("A user with this email address has already been registered", code="email_exists", status=422)

  token_current, token_new = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
  redirect = parse_url(f"{origin}/auth/callback?flow=email_change")
  mails = [AuthMail(to=new_email, action_type="email_change", action_url=build_action_url(origin, redirect, token_new, "email_change"))]
  if current_email:
    mails.append(AuthMail(to=current_email, action_type="email_change_current", action_url=build_action_url(origin, redirect, token_current, "email_change")))

  savepoint = await session.begin_nested()
  await session.execute(
    text("""
      UPDATE users
         SET email_change = :new, email_change_token_current = :current, email_change_token_new = :token_new,
             email_change_sent_at = now(), email_change_confirm_status = 0
       WHERE id = :u
    """),
    {"new": new_email, "current": _digest(token_current) if current_email else None, "token_new": _digest(token_new), "u": user_id},
  )
  try:
    await send_auth_mails(origin, mails)
  except AuthMailError as e:
    await savepoint.rollback()
    raise IdentityError("Error sending email change email", code="unexpected_failure", status=500) from e
  await savepoint.commit()


async def confirm_email_change(session: AsyncSession, token: str) -> EmailChangeStatus:
  """One confirmation link (`token_hash` in the link is the raw token): 'partial' when the other mailbox has not
  confirmed yet, 'done' when this completes the change (applied everywhere), 'failed' for an unknown, used or expired
  link or a provider refusal."""
  digest = _digest(token)
  row = (
    await session.execute(
      text("""
        SELECT id, auth0_sub, email, email_change, email_change_token_current, email_change_token_new, email_change_sent_at
          FROM users
         WHERE email_change IS NOT NULL AND (email_change_token_current = :d OR email_change_token_new = :d)
         FOR UPDATE
      """),
      {"d": digest},
    )
  ).one_or_none()
  if row is None or row.email_change_sent_at is None or row.email_change_sent_at < datetime.now(UTC) - EMAIL_CHANGE_TOKEN_TTL:
    return "failed"

  column = "email_change_token_current" if row.email_change_token_current == digest else "email_change_token_new"
  other = row.email_change_token_new if column == "email_change_token_current" else row.email_change_token_current
  if other is not None:
    await session.execute(text(f"UPDATE users SET {column} = NULL, email_change_confirm_status = 1 WHERE id = :u"), {"u": row.id})
    return "partial"

  old_email, new_email = row.email, row.email_change
  try:
    await identity_provider().update_user(row.auth0_sub, email=new_email, email_verified=True)
  except Exception as e:
    log.error("email change could not be applied at the identity provider", userId=str(row.id), error=repr(e))  # noqa: TRY400 - no traceback
    return "failed"
  await session.execute(
    text("""
      UPDATE users
         SET email = :new, email_verified = true, email_change = NULL, email_change_token_current = NULL,
             email_change_token_new = NULL, email_change_sent_at = NULL, email_change_confirm_status = 0
       WHERE id = :u
    """),
    {"new": new_email, "u": row.id},
  )
  await mail_service.sync_profile_email(session, row.id, new_email)
  await notifications_service.join_byra_teams_on_confirmed_email(session, row.id)
  if old_email:
    await unlink_old_address_identities(session, row.id, old_email, new_email, confirmed=True)
  log.info("email change completed", userId=str(row.id))
  return "done"
