import time
from typing import Annotated, Any

import httpx
import structlog
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from api.auth.schemas import UserInfo
from api.exceptions import ServiceUnavailableError
from api.settings import AuthMode, settings

log = structlog.get_logger()

security = HTTPBearer()

JWKS_CACHE_TTL = 3600
# Minimum gap between refreshes triggered by an unknown key id, so tokens with
# random `kid`s can't make us hammer Auth0.
JWKS_MIN_REFRESH_INTERVAL = 60


class JWKSClient:
  _jwks: dict | None = None
  _cache_timestamp: float = 0

  @classmethod
  def _is_cache_valid(cls) -> bool:
    if cls._jwks is None:
      return False
    return (time.monotonic() - cls._cache_timestamp) < JWKS_CACHE_TTL

  @classmethod
  def can_force_refresh(cls) -> bool:
    return (time.monotonic() - cls._cache_timestamp) >= JWKS_MIN_REFRESH_INTERVAL

  @classmethod
  async def get_jwks(cls, *, force_refresh: bool = False) -> dict | None:
    if force_refresh or not cls._is_cache_valid():
      uri = f"https://{settings.AUTH0_DOMAIN}/.well-known/jwks.json"
      try:
        async with httpx.AsyncClient(timeout=10.0) as client:
          response = await client.get(uri)
          response.raise_for_status()
          jwks = response.json()
      except (httpx.HTTPError, ValueError) as e:
        if cls._jwks is None:
          raise ServiceUnavailableError("Sign-in can't be checked right now.") from e
        # Auth0 is unreachable: keep checking tokens against the keys we have, and try again shortly.
        log.warning("JWKS refresh failed, using cached keys", uri=uri, error=str(e))
        cls._cache_timestamp = time.monotonic() - JWKS_CACHE_TTL + JWKS_MIN_REFRESH_INTERVAL
        return cls._jwks
      cls._jwks = jwks
      cls._cache_timestamp = time.monotonic()
      log.debug("JWKS cache refreshed", uri=uri)
    return cls._jwks

  @classmethod
  def clear_cache(cls) -> None:
    cls._jwks = None
    cls._cache_timestamp = 0


def _find_key(jwks: dict | None, kid: str | None) -> dict | None:
  for key in (jwks or {}).get("keys", []):
    if key.get("kid") == kid:
      return key
  return None


class InvalidTokenError(Exception):
  """The bearer token is malformed, expired, or not issued for the expected audience."""


async def _get_signing_key(token: str) -> dict | None:
  unverified_header = jwt.get_unverified_header(token)
  kid = unverified_header.get("kid")

  key = _find_key(await JWKSClient.get_jwks(), kid)
  if key is None and JWKSClient.can_force_refresh():
    # Unknown kid usually means Auth0 rotated its signing keys; refresh once
    # before rejecting, otherwise every login fails until the cache TTL expires.
    key = _find_key(await JWKSClient.get_jwks(force_refresh=True), kid)
  return key


async def decode_access_token(token: str, *, audience: str) -> dict[str, Any]:
  """Verify an Auth0 access token's signature, issuer, expiry and audience, and return its claims."""
  try:
    signing_key = await _get_signing_key(token)
    if signing_key is None:
      raise InvalidTokenError("Unable to find appropriate signing key")
    return jwt.decode(
      token,
      signing_key,
      algorithms=settings.AUTH0_ALGORITHMS,
      audience=audience,
      issuer=f"https://{settings.AUTH0_DOMAIN}/",
      # python-jose skips a check whose claim is missing; a token without them must not pass.
      options={"require_aud": True, "require_exp": True, "require_iss": True, "require_sub": True},
    )
  except JWTError as e:
    raise InvalidTokenError(str(e)) from e


DEV_TOKEN_PREFIX = "dev:"
DEV_SUB_PREFIX = "dev|"


def _dev_user(token: str) -> UserInfo:
  """`dev:<email>` under AUTH_MODE=dev (refused by settings outside development and testing): that email's user."""
  email = token.removeprefix(DEV_TOKEN_PREFIX).strip().lower()
  local, _, domain = email.partition("@")
  if not local or "." not in domain or len(email) > 255 or any(c.isspace() for c in email):
    raise InvalidTokenError("A dev token is 'dev:<email>'")
  return UserInfo(sub=f"{DEV_SUB_PREFIX}{email}", email=email, name=local)


async def authenticate_token(token: str) -> UserInfo:
  """The user a web API bearer token belongs to: a dev token in dev auth mode, otherwise a verified Auth0 token."""
  if settings.AUTH_MODE == AuthMode.dev and token.startswith(DEV_TOKEN_PREFIX):
    return _dev_user(token)
  if not settings.AUTH0_DOMAIN:
    raise InvalidTokenError("Auth0 is not configured")
  payload = await decode_access_token(token, audience=settings.AUTH0_AUDIENCE)
  client_id = payload.get("azp") or payload.get("client_id")
  if settings.AUTH0_CLIENT_IDS and client_id not in settings.AUTH0_CLIENT_IDS:
    raise InvalidTokenError(f"Token issued to an unknown application: {client_id}")
  return user_info_from_claims(payload)


def user_info_from_claims(payload: dict[str, Any]) -> UserInfo:
  """Verified access-token claims to the user the API acts for. The post-login Action adds the namespaced claims
  (FORTKNOX_AUTH0_CLAIMS_NAMESPACE): email, email_verified, app_metadata, amr, the Auth0 session id and has_verified_factor; `amr`
  containing "mfa" is the AAL2 session Accounted read from Supabase's `aal` claim. Auth0 access tokens carry no
  email by default, so the Action must add it (callers that need the address fall back to the identity provider)."""
  ns = settings.AUTH0_CLAIMS_NAMESPACE

  def claim(name: str) -> Any:
    return payload.get(f"{ns}{name}", payload.get(name))

  app_metadata = claim("app_metadata")
  amr = claim("amr")
  session_id = claim("session_id") or payload.get("sid")
  auth_time = claim("auth_time")
  has_factor = claim("has_verified_factor")
  email_verified = claim("email_verified")
  return UserInfo(
    has_verified_factor=has_factor if isinstance(has_factor, bool) else None,
    sub=payload["sub"],
    email=claim("email"),
    email_verified=email_verified if isinstance(email_verified, bool) else None,
    name=claim("name"),
    picture=claim("picture"),
    app_metadata=app_metadata if isinstance(app_metadata, dict) else {},
    aal=("aal2" if "mfa" in amr else "aal1") if isinstance(amr, list) else claim("aal") if isinstance(claim("aal"), str) else None,
    session_id=session_id if isinstance(session_id, str) else None,
    auth_time=auth_time if isinstance(auth_time, int) else None,
  )


async def verify_token(
  credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)],
) -> UserInfo:
  try:
    return await authenticate_token(credentials.credentials)
  except InvalidTokenError as e:
    log.warning("Token verification failed", error=str(e))
    raise HTTPException(
      status_code=status.HTTP_401_UNAUTHORIZED,
      detail="Invalid or expired token",
      headers={"WWW-Authenticate": "Bearer"},
    ) from None


CurrentUser = Annotated[UserInfo, Depends(verify_token)]
