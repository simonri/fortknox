from typing import Annotated

from fastapi import Depends

from api.auth.dependencies import verify_token
from api.auth.schemas import UserInfo
from api.common.db import DBContext, set_session_context
from api.models.user import User
from api.postgres import DBSession
from api.users.service import user_service


async def get_current_db_user(
  user_info: Annotated[UserInfo, Depends(verify_token)],
  session: DBSession,
) -> User:
  user = await user_service.get_or_create_by_sub(session, user_info.sub, user_info.email)
  # The acting user for the triggers. The tenancy module's RequestContext adds the company and actor.
  await set_session_context(session, DBContext(user_id=user.id))
  return user


CurrentDBUser = Annotated[User, Depends(get_current_db_user)]
