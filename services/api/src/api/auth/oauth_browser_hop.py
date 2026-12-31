"""The web app's hop in a partner's browser redirect.

Accounted's OAuth callbacks were same-origin routes that read the session cookie. Here the browser's page sits at the web
app's path and calls the API route of the same path with the bearer and `Accept: application/json` (the Enable Banking
precedent, open_banking/callback.py). In that mode a redirect answers 200 `{"redirect": url}`; a plain navigation keeps
the redirect."""

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.schemas import UserInfo
from api.common.whatwg_url import url_origin
from api.users.service import user_service

NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

_HOST_HEADERS = (b"host", b"x-forwarded-host")


def wants_json(request: Request) -> bool:
  return "application/json" in request.headers.get("accept", "").lower()


def browser_request(request: Request) -> Request:
  """The request as the browser addressed it: on the web app's call the host is that of the page's `Origin`, not the API's.
  Only the host changes hands here; the origin resolvers accept it when it is the app's or a registered brand's."""
  origin = url_origin(request.headers.get("origin") or "") if wants_json(request) else None
  if not origin or "://" not in origin:
    return request
  headers = [(name, value) for name, value in request.scope["headers"] if name.lower() not in _HOST_HEADERS]
  return Request({**request.scope, "headers": [*headers, (b"host", origin.split("://", 1)[1].encode())]}, request.receive)


def for_caller(request: Request, response: Response) -> Response:
  """A redirect as the web app's call reads it; anything else as it is."""
  location = response.headers.get("location")
  if location and wants_json(request):
    return JSONResponse({"redirect": location}, headers=NO_STORE)
  return response


def session_user_reader(session: AsyncSession, info: UserInfo | None) -> Callable[[], Awaitable[str | None]]:
  """`(await createClient()).auth.getUser()`: the id of the signed-in user, or None, read only when the flow asks."""

  async def read_session_user_id() -> str | None:
    if info is None:
      return None
    user = await user_service.get_or_create_by_sub(session, info.sub, info.email)
    return str(user.id)

  return read_session_user_id
