"""The BankID round trip between the browser, the web app and this API.

Accounted's /authorize and /callback were same-origin routes that read the session cookie. Here the browser's page sits at the web
app's /extensions/ext/skatteverket/{authorize,callback} and calls the API route of the same path with the bearer and
`Accept: application/json` (the Enable Banking precedent, open_banking/callback.py). In that mode a redirect answers 200
`{"redirect": url}` and the callback's outcome page its fields as JSON; a plain navigation keeps the redirects and the HTML page."""

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.common.whatwg_url import url_origin

_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def wants_json(request: Request) -> bool:
  return "application/json" in request.headers.get("accept", "").lower()


def browser_request(request: Request) -> Request:
  """The request as the browser addressed it: on the web app's call the host is that of the page's `Origin`, not the API's.
  Only the host changes hands here; resolve_oauth_origin accepts it when it is the app's or a registered brand's."""
  origin = url_origin(request.headers.get("origin") or "") if wants_json(request) else None
  if not origin or "://" not in origin:
    return request
  headers = [(name, value) for name, value in request.scope["headers"] if name.lower() != b"host"]
  return Request({**request.scope, "headers": [*headers, (b"host", origin.split("://", 1)[1].encode())]}, request.receive)


def for_caller(request: Request, response: Response) -> Response:
  """A redirect as the web app's call reads it; anything else as it is."""
  location = response.headers.get("location")
  if location and wants_json(request):
    return JSONResponse({"redirect": location}, headers=_NO_STORE)
  return response


def redirect(url: str) -> Response:
  return RedirectResponse(url, status_code=307)


def private_redirect(url: str) -> Response:
  """A 302 that no cache keeps and no referrer names: its URL carries a one-shot id."""
  return Response(None, 302, headers={"Location": url, **_NO_STORE})


def set_query_params(url: str, values: Mapping[str, str]) -> str:
  """`url` with each parameter set, in place of any it already carries."""
  parts = urlsplit(url)
  kept = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True) if name not in values]
  return urlunsplit(parts._replace(path=parts.path or "/", query=urlencode([*kept, *values.items()])))


def outcome_json(outcome: dict[str, Any]) -> Response:
  return JSONResponse(outcome, headers=_NO_STORE)
