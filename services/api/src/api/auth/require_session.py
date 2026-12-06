"""The session guard without the AAL2 gate (port of src/lib/auth/require-session.ts, ported early by auth.api.04).

Only for the routes that exist to reach AAL2 or to describe the session to its own auth pages: the MFA status and
unenrol routes and GET /auth/me. They run on /mfa/verify, /mfa/enroll, /account/set-password and /reset-password,
where the session is AAL1 by definition (the gate lets those paths through at AAL1, api.auth.mfa_gate
AAL1_SESSION_ROUTES). Every other route uses require_auth or with_route_context, which enforce the step-up.

Accounted asked GoTrue (getUser) for a live session and the authoritative factor list. Fortknox's caller is the
verified Auth0 token's user; an erased account's token is refused as require_auth refuses it, and the factor list
is the identity provider's (api.auth.identity), asked by the routes that answer with it.
"""

from dataclasses import dataclass

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.auth_route_helpers import auth_error
from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.models.user import User
from api.users.service import user_service


@dataclass(frozen=True, slots=True)
class SessionResult:
  user: User | None
  info: UserInfo | None
  error: JSONResponse | None


def not_signed_in() -> JSONResponse:
  return auth_error(401, "unauthorized", "Du är inte inloggad.", "You are not signed in.")


async def require_session_allowing_aal1(session: AsyncSession, info: UserInfo | None) -> SessionResult:
  if info is None or await user_service.is_anonymized_sub(session, info.sub):
    return SessionResult(None, None, not_signed_in())
  user = await user_service.get_or_create_by_sub(session, info.sub, info.email, email_verified=info.email_verified)
  await set_session_context(session, DBContext(user_id=user.id))
  return SessionResult(user, info, None)
