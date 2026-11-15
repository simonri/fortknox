"""Auth + MFA guard for user-scoped routes (port of src/lib/auth/require-auth.ts, ported early by auth.api.01).

For routes that run without a company context (user preferences, account deletion, the heartbeat): the caller is
the verified token's user (401 `{"error": "Unauthorized"}` otherwise), and on hosted a session below AAL2 of a user
who HAS a verified factor is refused with 403 `{"error": "MFA verification required"}`, whatever
FORTKNOX_REQUIRE_MFA says. Enrolment is never forced here.

Accounted verified the JWT locally (getClaims) and fell back to GoTrue's getUser on a pinning mismatch or a JWKS
outage. Fortknox has one path: the Auth0 access token is verified against the tenant's JWKS, issuer and audience
(api.auth.dependencies), and a token that fails is unauthenticated. The factor lookup is the identity provider's
(Auth0's authentication methods), never anything the client sent, and it fails closed.
"""

from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.identity import Factor, identity_provider
from api.auth.mfa import mfa_step_up_applies
from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.common.route_context import request_user
from api.models.user import User
from api.users.service import user_service

log = structlog.get_logger("auth/require-auth")

# The verified token's user, or None. Tests override `request_user`.
OptionalUserInfo = Annotated[UserInfo | None, Depends(request_user)]


@dataclass(frozen=True, slots=True)
class AuthResult:
  user: User | None
  info: UserInfo | None
  error: JSONResponse | None


def unauthorized() -> JSONResponse:
  return JSONResponse({"error": "Unauthorized"}, status_code=401)


def factors_include_verified(factors: list[Factor]) -> bool:
  return any(factor.status == "verified" for factor in factors)


async def session_is_mfa_assured(info: UserInfo) -> bool:
  """An AAL2 session passes with no round trip. Anything else asks the identity provider whether a verified factor
  exists: if one does, the session is below the level it could reach and is refused. A failed lookup is refused too
  (fail closed): a transient error must not switch MFA off."""
  if info.aal == "aal2":
    return True
  try:
    factors = await identity_provider().list_factors(info.sub)
  except Exception as e:
    log.exception("requireAuth: listFactors failed; treating session as not MFA-assured", error=repr(e))
    return False
  return not factors_include_verified(factors)


async def require_auth(session: AsyncSession, info: UserInfo | None) -> AuthResult:
  if info is None:
    return AuthResult(None, None, unauthorized())

  if mfa_step_up_applies(info) and not await session_is_mfa_assured(info):
    return AuthResult(None, None, JSONResponse({"error": "MFA verification required"}, status_code=403))

  user = await user_service.get_or_create_by_sub(session, info.sub, info.email)
  # The acting user for the audit and integrity triggers.
  await set_session_context(session, DBContext(user_id=user.id))
  return AuthResult(user, info, None)
