"""The session's own auth routes that stay with the API under Auth0 (ports of src/app/api/auth/me/route.ts,
src/app/api/auth/mfa/route.ts and src/app/api/auth/mfa/unenroll/route.ts).

They answer at AAL1 (require_session_allowing_aal1; the gate lists them in api.auth.mfa_gate AAL1_SESSION_ROUTES):
the auth pages and Säkerhet read them before the session is stepped up.

- GET /auth/me: the signed-in user as their own auth pages need it. The app_metadata flags are the identity
  provider's live record (Accounted's getUser), the token's copy when the provider cannot be asked; the pending
  address is users.email_change (api.auth.email_change_request); a session is never anonymous under Auth0.
- GET /auth/mfa: the provider's factor list and the session's assurance levels.
- POST /auth/mfa/unenroll: remove a factor. GoTrue refused a verified factor below AAL2 itself (insufficient_aal,
  which Säkerhet answers with the step-up); Auth0's Management API has no such rule, so the route applies it.

Auth0 authentication-method ids are not uuids (`totp|dev_...`), so `factorId` is a bounded id, not z.string().uuid()
(DECISIONS 2026-12-06). The TOTP and security-key enrolment and verification routes are Universal Login's MFA
(auth.web.01), not routes here.
"""

from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.auth.auth_route_helpers import auth_ok, gotrue_error_response
from api.auth.email_change_request import pending_email_change
from api.auth.identity import Factor, IdentityError, identity_provider
from api.auth.require_auth import OptionalUserInfo, factor_cache, factors_include_verified, has_verified_factor
from api.auth.require_session import require_session_allowing_aal1
from api.auth.schemas import UserInfo
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, ZString, max_len, min_len, regex, trim
from api.postgres import DBSession

log = structlog.get_logger("auth-session-routes")

router = APIRouter(tags=["auth"])

# The app_metadata flags the auth pages act on, and nothing else: has_password and bankid_linked (has-password.ts)
# and mfa_exempt_until (mfa.ts). All written only by the server.
EXPOSED_APP_METADATA = ("has_password", "bankid_linked", "mfa_exempt_until")

# GoTrue's refusal of a verified factor's removal below AAL2 (auth-js AuthApiError, code insufficient_aal).
AAL2_REQUIRED_TO_UNENROLL = "AAL2 required to unenroll verified factor"


class UnenrollBody(ZodModel):
  factorId: Annotated[ZString, trim(), min_len(1), max_len(256), regex(r"^[A-Za-z0-9_|:.-]+$")]


async def _live_app_metadata(info: UserInfo) -> dict[str, Any]:
  try:
    record = await identity_provider().get_user(info.sub)
  except Exception as e:
    log.warning("auth/me: identity provider lookup failed; answering the token's app_metadata", error=repr(e))
    record = None
  return record.app_metadata if record is not None else dict(info.app_metadata or {})


def _factor_json(factor: Factor) -> dict[str, Any]:
  return {"id": factor.id, "factor_type": factor.factor_type, "status": factor.status, "friendly_name": factor.friendly_name}


@router.get("/auth/me", summary="The signed-in user as their own auth pages need it")
async def get_session_user(session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_session_allowing_aal1(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None and auth.info is not None

  metadata = await _live_app_metadata(auth.info)
  pending = await pending_email_change(session, auth.user.id)
  return auth_ok(
    {
      "id": str(auth.user.id),
      "email": auth.user.email,
      "new_email": pending.email,
      "is_anonymous": False,
      "app_metadata": {key: metadata[key] for key in EXPOSED_APP_METADATA if key in metadata},
      "aal": {"currentLevel": auth.info.aal, "nextLevel": "aal2" if await has_verified_factor(auth.info) else "aal1"},
    }
  )


@router.get("/auth/mfa", summary="The user's MFA factors and the session's assurance levels")
async def get_mfa_status(session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_session_allowing_aal1(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.info is not None

  try:
    factors = await identity_provider().list_factors(auth.info.sub)
  except IdentityError as e:
    log.warning("listFactors rejected", status=e.status, code=e.code)
    return gotrue_error_response(e)
  return auth_ok(
    {
      "factors": [_factor_json(f) for f in factors],
      "currentLevel": auth.info.aal,
      "nextLevel": "aal2" if factors_include_verified(factors) else "aal1",
    }
  )


@router.post("/auth/mfa/unenroll", summary="Remove an MFA factor")
async def unenroll_mfa_factor(request: Request, session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_session_allowing_aal1(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.info is not None

  try:
    body = await validate_body(request, UnenrollBody)
  except ValidationFailed as failed:
    return failed.response

  return await _unenroll(auth.info, body.factorId)


async def _unenroll(info: UserInfo, factor_id: str) -> JSONResponse:
  provider = identity_provider()
  try:
    factors = await provider.list_factors(info.sub)
    factor = next((f for f in factors if f.id == factor_id), None)
    # Only a listed MFA factor can be removed here (GoTrue's unenroll knew no other), never the password or email
    # method Auth0 also lists under authentication-methods.
    if factor is None:
      raise IdentityError("Factor not found", code="mfa_factor_not_found", status=404)
    if factor.status == "verified" and info.aal != "aal2":
      raise IdentityError(AAL2_REQUIRED_TO_UNENROLL, code="insufficient_aal", status=403)
    await provider.delete_factor(info.sub, factor_id)
    # require_auth's cached answer must not outlive the factor it describes.
    await factor_cache.set(info.sub, factors_include_verified([f for f in factors if f.id != factor_id]))
  except IdentityError as e:
    log.warning("mfa.unenroll rejected", status=e.status, code=e.code)
    return gotrue_error_response(e)
  return auth_ok({"unenrolled": True})
