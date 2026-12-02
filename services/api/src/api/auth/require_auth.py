"""Auth + MFA guard for user-scoped routes (port of src/lib/auth/require-auth.ts, ported early by auth.api.01).

For routes that run without a company context (user preferences, account deletion, the heartbeat), and through
with_route_context for every company route: the caller is the verified token's user (401 `{"error":
"Unauthorized"}` otherwise), and on hosted a session below AAL2 of a user who HAS a verified factor is refused with
403 `{"error": "MFA verification required"}`, whatever FORTKNOX_REQUIRE_MFA says. Enrolment is never forced here.

Accounted verified the JWT locally (getClaims) and fell back to GoTrue's getUser on a pinning mismatch or a JWKS
outage. Fortknox has one path: the Auth0 access token is verified against the tenant's JWKS, issuer and audience
(api.auth.dependencies), and a token that fails is unauthenticated.

Whether the user has a verified factor comes from the token, as PLAN 4.4 says: the post-login Action puts the
namespaced `has_verified_factor` claim (from event.user.enrolledFactors) in the access token. Only a token minted
without the claim falls back to the identity provider (Auth0's authentication methods), cached per user in Redis for
a minute so an AAL1 request is not a Management API call each time, and failing closed.

Accounted's proxy ran getUser on every request, so an erased account's JWT died at once. Fortknox refuses a token
whose account was erased (profiles.anonymized_at set) with the same 401, and get_or_create_by_sub never writes the
token's address back into the tombstone.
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
from api.common.route_context import bearer_request_user, request_user
from api.models.user import User
from api.users.service import user_service

log = structlog.get_logger("auth/require-auth")

# The verified token's user, or None, on a route marked as bearer-authenticated. Tests override `request_user`.
OptionalUserInfo = Annotated[UserInfo | None, Depends(bearer_request_user)]
# The same user without the OpenAPI marking, for a dependency that runs in front of public routes too.
UnmarkedUserInfo = Annotated[UserInfo | None, Depends(request_user)]


@dataclass(frozen=True, slots=True)
class AuthResult:
  user: User | None
  info: UserInfo | None
  error: JSONResponse | None


def unauthorized() -> JSONResponse:
  return JSONResponse({"error": "Unauthorized"}, status_code=401)


def factors_include_verified(factors: list[Factor]) -> bool:
  return any(factor.status == "verified" for factor in factors)


class FactorCache:
  """Whether a user has a verified factor, cached in Redis per sub for `ttl_seconds` (0 turns the cache off). A
  failed lookup is never cached, and a Redis error just means asking the provider. Off under the test settings
  (tests reuse subs against a shared Redis) unless a test sets `ttl_seconds`."""

  DEFAULT_TTL_SECONDS = 60

  def __init__(self, ttl_seconds: int | None = None) -> None:
    self._ttl_seconds = ttl_seconds

  @property
  def ttl_seconds(self) -> int:
    if self._ttl_seconds is not None:
      return self._ttl_seconds
    from api.settings import settings

    return 0 if settings.is_testing() else self.DEFAULT_TTL_SECONDS

  @ttl_seconds.setter
  def ttl_seconds(self, value: int | None) -> None:
    self._ttl_seconds = value

  @staticmethod
  def key(sub: str) -> str:
    return f"auth:has_verified_factor:{sub}"

  async def get(self, sub: str) -> bool | None:
    if self.ttl_seconds <= 0:
      return None
    from api.redis import create_redis

    try:
      redis = create_redis("app")
      try:
        value = await redis.get(self.key(sub))
      finally:
        await redis.aclose()
    except Exception as e:
      log.warning("factor cache read failed", error=repr(e))
      return None
    return None if value is None else value == "1"

  async def set(self, sub: str, has_verified: bool) -> None:
    if self.ttl_seconds <= 0:
      return
    from api.redis import create_redis

    try:
      redis = create_redis("app")
      try:
        await redis.set(self.key(sub), "1" if has_verified else "0", ex=self.ttl_seconds)
      finally:
        await redis.aclose()
    except Exception as e:
      log.warning("factor cache write failed", error=repr(e))


factor_cache = FactorCache()


async def has_verified_factor(info: UserInfo) -> bool | None:
  """The token's has_verified_factor claim, else the (cached) identity provider's answer; None when the lookup
  failed."""
  if info.has_verified_factor is not None:
    return info.has_verified_factor
  cached = await factor_cache.get(info.sub)
  if cached is not None:
    return cached
  try:
    factors = await identity_provider().list_factors(info.sub)
  except Exception as e:
    log.exception("requireAuth: listFactors failed; treating session as not MFA-assured", error=repr(e))
    return None
  verified = factors_include_verified(factors)
  await factor_cache.set(info.sub, verified)
  return verified


async def session_is_mfa_assured(info: UserInfo) -> bool:
  """An AAL2 session passes with no lookup. Anything else is refused when the user has a verified factor (the
  session is below the level it could reach), and when that cannot be determined (fail closed: a transient error
  must not switch MFA off)."""
  if info.aal == "aal2":
    return True
  verified = await has_verified_factor(info)
  return verified is False


async def require_auth(session: AsyncSession, info: UserInfo | None) -> AuthResult:
  if info is None:
    return AuthResult(None, None, unauthorized())

  # An erased account: a token minted before the erasure is dead, as GoTrue's getUser made it. Checked before the
  # step-up, as getUser failed before anything else was asked.
  if await user_service.is_anonymized_sub(session, info.sub):
    return AuthResult(None, None, unauthorized())

  if mfa_step_up_applies(info) and not await session_is_mfa_assured(info):
    return AuthResult(None, None, JSONResponse({"error": "MFA verification required"}, status_code=403))

  user = await user_service.get_or_create_by_sub(session, info.sub, info.email, email_verified=info.email_verified)
  # The acting user for the audit and integrity triggers.
  await set_session_context(session, DBContext(user_id=user.id))
  return AuthResult(user, info, None)
