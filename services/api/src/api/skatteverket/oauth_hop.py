"""The BankID round trip between the browser, the web app and this API.

Accounted's /authorize and /callback were same-origin routes that read the session cookie. Here the browser's page sits at the web
app's /extensions/ext/skatteverket/{authorize,callback} and calls the API route of the same path with the bearer and
`Accept: application/json` (the Enable Banking precedent, open_banking/callback.py). In that mode a redirect answers 200
`{"redirect": url}` and the callback's outcome page its fields as JSON; a plain navigation keeps the redirects and the HTML page."""

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.responses import JSONResponse, RedirectResponse, Response

from api.auth.oauth_browser_hop import NO_STORE, browser_request, for_caller, wants_json

__all__ = ["browser_request", "for_caller", "outcome_json", "private_redirect", "redirect", "set_query_params", "wants_json"]


def redirect(url: str) -> Response:
  return RedirectResponse(url, status_code=307)


def private_redirect(url: str) -> Response:
  """A 302 that no cache keeps and no referrer names: its URL carries a one-shot id."""
  return Response(None, 302, headers={"Location": url, **NO_STORE})


def set_query_params(url: str, values: Mapping[str, str]) -> str:
  """`url` with each parameter set, in place of any it already carries."""
  parts = urlsplit(url)
  kept = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True) if name not in values]
  return urlunsplit(parts._replace(path=parts.path or "/", query=urlencode([*kept, *values.items()])))


def outcome_json(outcome: dict[str, Any]) -> Response:
  return JSONResponse(outcome, headers=NO_STORE)
