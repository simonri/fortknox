"""The door every /formation route goes through (port of src/lib/formation/route.ts). A formation exists before its
company does, so these routes cannot use with_route_context (it requires an active company); they call require_auth
directly, the sanctioned opt-out that still enforces MFA. company_formations is filtered by the signed-in user in every
statement (store.py). Raised errors become the canonical envelope.

Accounted refused its anonymous (sandbox) sessions here; Fortknox has no anonymous users (Auth0 login)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.auth.schemas import UserInfo
from api.common.errors import error_response
from api.common.logger import create_logger
from api.companies.http import require_auth
from api.logging import Logger
from api.models.user import User


@dataclass(frozen=True, slots=True)
class FormationRouteContext:
  user: User
  session: AsyncSession
  log: Logger


async def formation_route(
  name: str, session: AsyncSession, route_user: UserInfo | None, handler: Callable[[FormationRouteContext], Awaitable[Response]]
) -> Response:
  log = create_logger("formation", {"route": name})
  user = await require_auth(session, route_user)
  if isinstance(user, Response):
    return user
  try:
    return await handler(FormationRouteContext(user=user, session=session, log=log))
  except Exception as err:
    return error_response(err, log)
