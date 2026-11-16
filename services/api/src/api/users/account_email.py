"""POST /account/email: the login-address change (port of src/app/api/account/email/route.ts).

Nothing changes immediately: both the current and the new mailbox get a confirmation link, and the address moves only
after both are clicked (api.auth.email_change_request; GoTrue's secure email change in Accounted). The change is a
credential rotation, so it is refused below AAL2 for a user with a verified factor, as GoTrue's guard refused it.

Re-requesting the address already awaiting confirmation is a no-op success while the pending mails are fresh (30
minutes), so a double click never voids the links just sent; after that the change restarts and both mails are
re-sent. claim_email_change_request (channels) is the cross-instance gate in front of the re-issue: exactly one
caller per user, address and window proceeds. Best effort: when the claim itself fails the change proceeds without
it, and a refused change releases the claim so a retry is clean.

Links land on the request's trusted origin (tenancy's trusted-app-origin), never on request.url; a brands lookup
failure is a 503 before anything is claimed or sent.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import structlog
from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator

from api.auth.email_change_request import pending_email_change, request_email_change
from api.auth.identity import IdentityError
from api.auth.require_auth import OptionalUserInfo, require_auth
from api.common.error_messages import get_error_message
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, email, max_len, trim
from api.companies import service as companies_service
from api.companies.service import BrandLookupFailedError
from api.mail import service as mail_service
from api.postgres import DBSession
from api.users.account import account_email

log = structlog.get_logger("api/account/email")

# How long a pending change counts as fresh enough that re-submitting the same address is a no-op.
FRESH_PENDING = timedelta(minutes=30)


def _lower(value: Any) -> Any:
  return value.lower() if isinstance(value, str) else value


class ChangeEmailBody(ZodModel):
  # z.string().trim().toLowerCase().max(320).pipe(z.string().email())
  email: Annotated[ZString, BeforeValidator(_lower), trim(), max_len(320), email()]


def _ok(address: str, *, resent: bool) -> JSONResponse:
  return JSONResponse({"data": {"ok": True, "pending_email": address, "resent": resent}})


async def change_email(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None and auth.info is not None
  user, user_info = auth.user, auth.info

  try:
    body = await validate_body(request, ChangeEmailBody)
  except ValidationFailed as failed:
    return failed.response
  address = body.email

  current = await account_email(user_info, user.email)
  if current and address == current.lower():
    return JSONResponse({"error": "Det är redan din e-postadress."}, status_code=400)

  pending = await pending_email_change(session, user.id)
  if pending.email and address == pending.email.lower():
    fresh = pending.sent_at is not None and datetime.now(UTC) - pending.sent_at < FRESH_PENDING
    if fresh:
      return _ok(address, resent=False)

  try:
    origin = await companies_service.resolve_request_app_origin(request.headers, str(request.url))
  except BrandLookupFailedError:
    log.warning("email change refused: brand lookup failed", userId=str(user.id))
    return JSONResponse({"error": "Tillfälligt fel. Försök igen om en stund."}, status_code=503)

  claim_error: BaseException | None = None
  try:
    async with session.begin_nested():
      claimed = await mail_service.claim_email_change_request(session, user.id, address, int(FRESH_PENDING.total_seconds()))
  except Exception as e:
    claim_error = e
    log.warning("email change claim failed; proceeding without it", userId=str(user.id), code=getattr(e, "code", None), error=repr(e))
  else:
    if claimed is False:
      return _ok(address, resent=False)

  try:
    await request_email_change(session, user_id=user.id, info=user_info, current_email=current, new_email=address, origin=origin)
  except IdentityError as error:
    log.warning("email change request failed", userId=str(user.id), code=error.code, status=error.status)
    # Nothing was sent, so the claim must not block a retry.
    if claim_error is None:
      try:
        async with session.begin_nested():
          await mail_service.release_email_change_request(session, user.id)
      except Exception as e:
        log.warning("email change claim release failed", userId=str(user.id), error=repr(e))
    # Addresses are unique per account: a change to a registered address is refused, never merged.
    if error.code == "email_exists" or re.search(r"already.*registered", error.message or "", re.IGNORECASE):
      return JSONResponse({"error": "E-postadressen används redan av ett annat konto."}, status_code=409)
    message = get_error_message(error)
    return JSONResponse({"error": message if isinstance(message, str) and message else "Kunde inte begära e-poständring. Försök igen."}, status_code=400)

  log.info("email change requested", userId=str(user.id))
  return _ok(address, resent=True)
