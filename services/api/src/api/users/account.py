"""Account deletion and password set/change (ports of src/app/api/account/delete/route.ts and password/route.ts).

Both run without a company context (a user with zero companies must reach them) and authenticate with
require_auth, so the MFA step-up still applies on hosted.

Deletion: the users row stays as a tombstone for the foreign keys of BFL-retained bookkeeping; the personal data is
erased by api.common.account_erasure.anonymize_user_account (refused with the blockers while the user owns a live
company) and account.deleted is emitted best effort inside that transaction, which is then committed. Only then come
the steps outside the database: the mailbox grants read before the erasure are revoked, and the Auth0 user is deleted
(blocked and scrubbed when the delete fails), which takes the address, metadata, identities, factors and sessions
Accounted's erasure wiped from auth.users.

Password: the single write path for a password. A first-time set (no known password per user_has_password: BankID
users) goes through the identity provider directly; a change is refused, as GoTrue's AAL2 guard refused it, when the
session is below AAL2 and the user has a verified factor. Either way has_password is flipped afterwards (Auth0
app_metadata, read-merge-write, and users.has_password). The answer is ok only when every OTHER session of the user is
confirmed ended (CASA 2.2.2): the provider's sessions other than the request's are revoked, three attempts 150 ms and
500 ms apart, and an unconfirmed revocation is 500 PASSWORD_CHANGED_REVOCATION_UNCONFIRMED with
details.passwordChanged (the password is never rolled back).
"""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.email_change_request import AAL2_REQUIRED
from api.auth.identity import IdentityError, IdentityProvider, identity_provider
from api.auth.password_change_result import PASSWORD_CHANGED_REVOCATION_UNCONFIRMED, PasswordChangedDetails
from api.auth.passwords import user_has_password
from api.auth.require_auth import OptionalUserInfo, factors_include_verified, require_auth
from api.auth.schemas import UserInfo
from api.auth.session_timeout import session_timeout_store
from api.common.account_erasure import AccountErasureError, anonymize_user_account
from api.common.analytics.delete_person import delete_posthog_person
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.utils import sleep
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import RefineCtx, ZodModel, ZString, email, min_len, zod_refine
from api.events import bus
from api.events.types import AccountDeleted, event
from api.mail import service as mail_service
from api.postgres import DBSession

delete_log = structlog.get_logger("api/account/delete")
password_log = structlog.get_logger("api/account/password")

# Pauses before the second and the third attempt to end the other sessions.
REVOCATION_RETRY_DELAYS_MS = (150, 500)
REVOCATION_ATTEMPTS = len(REVOCATION_RETRY_DELAYS_MS) + 1


class DeleteAccountBody(ZodModel):
  confirm_email: Annotated[ZString, email()]


class SetPasswordBody(ZodModel):
  password: Annotated[ZString, min_len(8, "Lösenordet måste vara minst 8 tecken")]

  @zod_refine
  def _strength(self) -> "SetPasswordBody":
    ctx = RefineCtx()
    value = self.password
    if not (
      any("a" <= c <= "z" for c in value)
      and any("A" <= c <= "Z" for c in value)
      and any(c.isascii() and c.isdigit() for c in value)
      and any(not (c.isascii() and c.isalnum()) for c in value)
    ):
      ctx.add("Lösenordet måste innehålla versaler, gemener, siffror och specialtecken", ["password"])
    ctx.done()
    return self


async def delete_account(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None and auth.info is not None
  user, user_info = auth.user, auth.info

  try:
    body = await validate_body(request, DeleteAccountBody)
  except ValidationFailed as failed:
    return failed.response

  address = await account_email(user_info, user.email)
  if not address or body.confirm_email.strip().lower() != address.lower():
    return JSONResponse({"error": "E-postadressen stämmer inte överens med ditt konto."}, status_code=400)

  # Mailbox grants, read while the tokens still exist; revoked only after the erasure succeeded.
  grants = None
  try:
    grants = await mail_service.prepare_grant_revocation(user.id)
  except Exception as e:
    delete_log.error("could not read mailbox grants before erasure", userId=str(user.id), err=repr(e))

  try:
    async with session.begin_nested():
      await anonymize_user_account(session, user.id, caller_user_id=user.id)
      # GoTrue's pending email change lived on auth.users and the erasure blanked it; Fortknox holds it on users.
      await clear_pending_email_change(session, user.id)
  except AccountErasureError as e:
    if e.sqlstate == "P0001":
      rows = await session.execute(
        text("""
          SELECT c.id, c.name FROM company_members cm JOIN companies c ON c.id = cm.company_id
           WHERE cm.user_id = :u AND cm.role = 'owner' AND c.archived_at IS NULL
        """),
        {"u": user.id},
      )
      return JSONResponse(
        {
          "error": "Du måste radera eller överlåta dina företag innan du kan radera kontot.",
          "blockers": [{"id": str(r.id), "name": r.name} for r in rows],
        },
        status_code=409,
      )
    delete_log.error("anonymize_user_account failed", userId=str(user.id), error=str(e))
    return JSONResponse({"error": "Kunde inte radera kontot. Försök igen."}, status_code=500)
  except Exception as e:
    delete_log.error("anonymize_user_account failed", userId=str(user.id), error=repr(e))
    return JSONResponse({"error": "Kunde inte radera kontot. Försök igen."}, status_code=500)

  # account.deleted, inside the erasure's transaction (sync handlers run there) but best effort: Accounted's
  # eventBus.emit could never throw (Promise.allSettled, handler errors only logged), so a failing emit must not roll
  # the erasure back. Its own savepoint keeps a failed handler's writes out of the erasure.
  try:
    async with session.begin_nested():
      deleted_at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
      await bus.event_bus.emit(event(AccountDeleted(user_id=str(user.id), deleted_at=deleted_at)), session=session)
  except Exception as e:
    delete_log.error("account.deleted emit failed", userId=str(user.id), err=repr(e))

  # The erasure is committed before any irreversible step outside the database: from here on nothing rolls it back.
  await session.commit()

  if grants is not None:
    try:
      await grants.revoke()
    except Exception as e:
      delete_log.error("mailbox grants not revoked after erasure", userId=str(user.id), err=repr(e))

  # The person's analytics at PostHog (profile, events, session recordings). Best effort and never blocking, as
  # deletePostHogPerson never threw.
  try:
    await delete_posthog_person(str(user.id))
  except Exception as e:
    delete_log.error("analytics person not deleted after erasure", userId=str(user.id), err=repr(e))

  await erase_identity(user_info.sub, user.id)

  # Best effort, Accounted's supabase.auth.signOut(): the user's session-timeout state goes with the account.
  try:
    await session_timeout_store.clear_user(str(user.id))
  except Exception as e:
    delete_log.warning("session state not cleared after erasure", userId=str(user.id), err=repr(e))

  return JSONResponse({"success": True})


async def account_email(info: UserInfo, stored: str | None) -> str | None:
  """The account's login address: the token's namespaced email claim, else the users row, else (a token minted
  without the claim, a row never given one) the identity provider's record."""
  if info.email:
    return info.email
  if stored:
    return stored
  try:
    record = await identity_provider().get_user(info.sub)
  except Exception as e:
    delete_log.warning("identity provider lookup for the account address failed", err=repr(e))
    return None
  return record.email if record else None


async def clear_pending_email_change(session: AsyncSession, user_id: UUID) -> None:
  await session.execute(
    text("""
      UPDATE users
         SET email_change = NULL, email_change_token_current = NULL, email_change_token_new = NULL,
             email_change_sent_at = NULL, email_change_confirm_status = 0
       WHERE id = :u
    """),
    {"u": user_id},
  )


async def erase_identity(sub: str, user_id: UUID) -> None:
  """Delete the Auth0 user: the address, user_metadata, identities, MFA factors and sessions Accounted's erasure
  wiped from auth.users go with it, and the address may sign up again (migration 20260910221107). When the delete
  fails the user is blocked and its metadata scrubbed instead (Accounted's ~100-year ban), and the failure is logged
  for a retry by hand."""
  provider = identity_provider()
  try:
    await provider.delete_user(sub)
    return
  except Exception as e:
    delete_log.error("Failed to delete the identity of an anonymized user; blocking it instead", userId=str(user_id), err=repr(e))
  try:
    await provider.update_user(sub, blocked=True, user_metadata={}, app_metadata={})
  except Exception as e:
    delete_log.error("Failed to ban anonymized user", userId=str(user_id), err=repr(e))


def _identity_error_message(error: BaseException) -> str:
  message = get_error_message(error) if isinstance(error, IdentityError) else None
  return message if isinstance(message, str) and message else "Kunde inte uppdatera lösenord. Försök igen."


async def set_password(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None and auth.info is not None
  user, user_info = auth.user, auth.info

  try:
    body = await validate_body(request, SetPasswordBody)
  except ValidationFailed as failed:
    return failed.response

  # One definition of "a known password" (api.auth.passwords): an email signup carries no flag and still knows its
  # password, so its change keeps the AAL2 guard.
  is_first_time_set = not user_has_password(user_info)
  provider = identity_provider()

  update_error: BaseException | None = None
  try:
    if not is_first_time_set and user_info.aal != "aal2" and factors_include_verified(await provider.list_factors(user_info.sub)):
      raise IdentityError(AAL2_REQUIRED, code="insufficient_aal", status=422)
    await provider.update_user(user_info.sub, password=body.password)
  except Exception as e:
    update_error = e

  if update_error is not None:
    password_log.warning(
      "password update failed",
      userId=str(user.id),
      isFirstTimeSet=is_first_time_set,
      code=getattr(update_error, "code", None),
      status=getattr(update_error, "status", None),
    )
    return JSONResponse({"error": _identity_error_message(update_error)}, status_code=400)

  flag_write_ok = False
  try:
    current = await provider.get_user(user_info.sub)
    prior: dict[str, Any] = dict(current.app_metadata) if current else {}
    await provider.update_user(user_info.sub, app_metadata={**prior, "has_password": True})
    async with session.begin_nested():
      await session.execute(text("UPDATE users SET has_password = true WHERE id = :u"), {"u": user.id})
    flag_write_ok = True
  except Exception as e:
    password_log.error("failed to flip has_password flag after successful password set", userId=str(user.id), err=repr(e))

  # After the flag write, as Accounted minted its new session after it. Accounted's admin write (first-time set)
  # ended every session and restoreSession minted a new one; Auth0's Management API writes both paths and the API
  # cannot mint a browser session, so the answer is whether the request's session is still live at the provider.
  session_kept = await _session_live(provider, user_info, user.id)

  # The provider's revocation needs no session to ask with: the other sessions are ended either way, every session
  # when the request's own is gone (DECISIONS auth.delta.01).
  other_sessions_ended = await end_other_sessions(provider, user_info.sub, user_info.session_id if session_kept else None, user.id)

  password_log.info(
    "password set",
    userId=str(user.id),
    isFirstTimeSet=is_first_time_set,
    flagWriteOk=flag_write_ok,
    otherSessionsEnded=other_sessions_ended,
    sessionKept=session_kept,
  )

  if not other_sessions_ended:
    # The password stands. Never ok: the caller must not tell the user that the old password's sessions are gone
    # when nothing confirmed it.
    details: PasswordChangedDetails = {"passwordChanged": True, "otherSessionsEnded": False, "sessionKept": session_kept}
    return error_response_from_code(
      PASSWORD_CHANGED_REVOCATION_UNCONFIRMED,
      password_log.bind(userId=str(user.id), isFirstTimeSet=is_first_time_set),
      details=details,
      reason=f"the password was written, but the identity provider did not confirm the end of the other sessions in {REVOCATION_ATTEMPTS} attempts",
    )

  return JSONResponse({"data": {"ok": True, "otherSessionsEnded": other_sessions_ended, "sessionKept": session_kept}})


async def _session_live(provider: IdentityProvider, user_info: UserInfo, user_id: UUID) -> bool:
  """Whether the session that made the request is still one of the user's live sessions at the provider. A token
  without a session id names no session to keep."""
  if not user_info.session_id:
    return False
  try:
    return user_info.session_id in await provider.list_sessions(user_info.sub)
  except Exception as e:
    password_log.error("no session after the password write: reading the sessions failed", userId=str(user_id), err=repr(e))
    return False


async def end_other_sessions(provider: IdentityProvider, sub: str, keep_session_id: str | None, user_id: UUID) -> bool:
  """Revoke every session of the user except `keep_session_id` (all of them when None). Returns whether the provider
  confirmed it. An unconfirmed attempt is tried again after a short pause, three attempts in all: a blip at the
  provider right after the write should not cost the user an error they can do nothing about. The caller logs the
  final outcome at error level."""
  for attempt in range(1, REVOCATION_ATTEMPTS + 1):
    if attempt > 1:
      await sleep(REVOCATION_RETRY_DELAYS_MS[attempt - 2])
    failure = await _revoke_other_sessions(provider, sub, keep_session_id)
    if failure is None:
      return True
    password_log.warning(
      "ending other sessions after a password change was not confirmed",
      userId=str(user_id),
      attempt=attempt,
      attempts=REVOCATION_ATTEMPTS,
      **failure,
    )
  return False


async def _revoke_other_sessions(provider: IdentityProvider, sub: str, keep_session_id: str | None) -> dict[str, Any] | None:
  """One round of revocation: None when the provider accepted every revocation, else why not."""
  try:
    for session_id in await provider.list_sessions(sub):
      if session_id != keep_session_id:
        await provider.revoke_session(session_id)
  except IdentityError as e:
    return {"why": "refused", "code": e.code, "status": e.status}
  except Exception as e:
    return {"why": "threw", "err": repr(e)}
  return None
