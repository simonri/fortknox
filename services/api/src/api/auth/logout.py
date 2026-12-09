"""POST /auth/logout (port of src/app/api/auth/logout/route.ts, ported early by auth.delta.01).

Revokes the caller's session at the identity provider: scope 'local' (the default, every sign-out button) ends this
session, 'global' ends every session of the user on every device (Säkerhet's "Logga ut från alla enheter", and the
way out a password change that could not confirm the other devices offers). Each Auth0 session revocation also
revokes the refresh tokens issued under it.

Needs no valid session: without one there is nothing to revoke, and the answer is the same. If the provider refuses
the revocation the answer still says 200 with `revoked: false`, so the page can tell the user the other devices are
not confirmed signed out.

What changed with the platform: the session is the Auth0 SPA's, not a cookie the API writes, so the session-cookie
deletion has no counterpart here; the session-bound helper cookies live in the browser and the web sign-out
(lib/auth/session-client.ts) clears them. The request carries a bearer token rather than a cookie, so the
cross-site guard (rejectCrossSiteAuthRequest) has nothing to protect and is not applied (DECISIONS 2026-12-02).
"""

from typing import Literal

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.auth.identity import IdentityError, identity_provider
from api.auth.require_auth import OptionalUserInfo
from api.users.account import revoke_other_sessions

log = structlog.get_logger("auth-logout")

router = APIRouter(tags=["auth"])

LogoutScope = Literal["global", "local"]

_NO_STORE = {"Cache-Control": "no-store"}


async def _parse_scope(request: Request) -> LogoutScope | None:
  """The requested scope ('local' when absent), or None for a body the schema refuses."""
  try:
    body = await request.json()
  except Exception:
    body = {}
  if body is None:
    body = {}
  if not isinstance(body, dict):
    return None
  scope = body.get("scope", "local")
  if scope == "global" or scope == "local":
    return scope
  return None


async def _revoke(info_sub: str, session_id: str | None, scope: LogoutScope) -> bool:
  provider = identity_provider()
  if scope == "global":
    failure = await revoke_other_sessions(provider, info_sub, None)
    if failure is not None:
      log.warning("signOut was refused by the auth server", scope=scope, **failure)
    return failure is None
  if not session_id:
    return True
  try:
    await provider.revoke_session(session_id)
  except IdentityError as e:
    log.warning("signOut was refused by the auth server", scope=scope, status=e.status, code=e.code)
    return False
  except Exception as e:
    log.warning("signOut threw", scope=scope, error=repr(e))
    return False
  return True


@router.post("/auth/logout", summary="Revoke this session, or every session of the user")
async def logout(request: Request, info: OptionalUserInfo) -> JSONResponse:
  scope = await _parse_scope(request)
  if scope is None:
    return JSONResponse(
      {"error": {"code": "validation_error", "message": "Ogiltig utloggning.", "message_en": "Invalid sign-out request."}},
      status_code=400,
      headers=_NO_STORE,
    )
  revoked = True if info is None else await _revoke(info.sub, info.session_id, scope)
  return JSONResponse({"data": {"revoked": revoked}}, headers=_NO_STORE)
