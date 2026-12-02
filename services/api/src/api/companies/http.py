"""requireAuth() for the routes that need a signed-in user but no active company (Accounted's sanctioned
withRouteContext opt-out): user-level reads, the byrå cockpit, the onboarding search.

Built from the same pieces as with_route_context (the request_user dependency, the users upsert, the transaction
context), so whatever auth adds to authentication (MFA step-up) reaches these routes too.
"""

from typing import Annotated

from fastapi import Depends
from fastapi.responses import JSONResponse

from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.common.route_context import request_user, unauthorized_response
from api.models.user import User
from api.postgres import AsyncSession
from api.users.service import user_service

RouteUser = Annotated[UserInfo | None, Depends(request_user)]


async def require_auth(session: AsyncSession, route_user: UserInfo | None) -> User | JSONResponse:
  """The signed-in user, set as the transaction's actor; or requireAuth's 401 {"error": "Unauthorized"}."""
  if route_user is None:
    return unauthorized_response()
  user = await user_service.get_or_create_by_sub(session, route_user.sub, route_user.email, email_verified=route_user.email_verified)
  await set_session_context(session, DBContext(user_id=user.id, actor_type="user"))
  return user
