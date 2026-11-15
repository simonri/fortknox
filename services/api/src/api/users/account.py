"""Account deletion and password set/change (ports of src/app/api/account/delete/route.ts and password/route.ts).

Both run without a company context (a user with zero companies must reach them) and authenticate with
require_auth, so the MFA step-up still applies on hosted.

Deletion: the users row stays as a tombstone for the foreign keys of BFL-retained bookkeeping; the personal data is
erased by api.common.account_erasure.anonymize_user_account (refused with the blockers while the user owns a live
company), the mailbox grants read before it are revoked after it, the Auth0 user is blocked (Accounted banned the
GoTrue row), and account.deleted is emitted.

Password: the single write path for a password. A first-time set (has_password not true: BankID-only users) goes
through the identity provider directly; a change is refused, as GoTrue's AAL2 guard refused it, when the session is
below AAL2 and the user has a verified factor. Either way has_password is flipped afterwards (Auth0 app_metadata,
read-merge-write, and users.has_password).
"""

from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from api.auth.identity import IdentityError, identity_provider
from api.auth.require_auth import OptionalUserInfo, factors_include_verified, require_auth
from api.common.account_erasure import AccountErasureError, anonymize_user_account
from api.common.error_messages import get_error_message
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import RefineCtx, ZodModel, ZString, email, min_len, zod_refine
from api.events import bus
from api.mail import service as mail_service
from api.postgres import DBSession

delete_log = structlog.get_logger("api/account/delete")
password_log = structlog.get_logger("api/account/password")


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


# GoTrue's refusal of a credential change below AAL2 for a user with MFA (surfaced verbatim so the client steps up).
AAL2_REQUIRED = "AAL2 session is required to update email or password when MFA is enabled"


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

  address = user_info.email or user.email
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

  if grants is not None:
    try:
      await grants.revoke()
    except Exception as e:
      delete_log.error("mailbox grants not revoked after erasure", userId=str(user.id), err=repr(e))

  # Block the Auth0 user (Accounted's ~100-year ban): defense in depth, nothing else on the identity is written here.
  try:
    await identity_provider().update_user(user_info.sub, blocked=True)
  except Exception as e:
    delete_log.error("Failed to ban anonymized user", userId=str(user.id), err=repr(e))

  await bus.emit("account.deleted", {"userId": str(user.id), "deletedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z")})

  return JSONResponse({"success": True})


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

  is_first_time_set = user_info.app_metadata.get("has_password") is not True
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

  password_log.info("password set", userId=str(user.id), isFirstTimeSet=is_first_time_set, flagWriteOk=flag_write_ok)
  return JSONResponse({"data": {"ok": True}})
