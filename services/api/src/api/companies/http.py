"""requireAuth() for the routes that need a signed-in user but no active company (Accounted's sanctioned
withRouteContext opt-out): user-level reads, the byrå cockpit, the onboarding search.

Built from the same pieces as with_route_context (the request_user dependency, the users upsert, the transaction
context), so whatever auth adds to authentication (MFA step-up) reaches these routes too.
"""

from typing import Annotated

from fastapi import Depends
from fastapi.responses import JSONResponse

from api.auth.require_auth import require_auth as auth_require_auth
from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.common.route_context import request_user, unauthorized_response
from api.models.user import User
from api.postgres import AsyncSession

RouteUser = Annotated[UserInfo | None, Depends(request_user)]


async def require_auth(session: AsyncSession, route_user: UserInfo | None) -> User | JSONResponse:
  """The signed-in user, set as the transaction's actor; or requireAuth's refusal: 401 {"error": "Unauthorized"}, or
  on hosted the MFA step-up's 403 for an AAL1 session of a user with a verified factor (api.auth.require_auth)."""
  if route_user is None:
    return unauthorized_response()
  auth = await auth_require_auth(session, route_user)
  if auth.error is not None or auth.user is None:
    return auth.error or unauthorized_response()
  user = auth.user
  await set_session_context(session, DBContext(user_id=user.id, actor_type="user"))
  return user
