"""The CSP half of Accounted's edge proxy (src/proxy.ts `proxy()` + prepareContentSecurityPolicy) on the API's responses.

Accounted's proxy put a fresh per-request nonce Content-Security-Policy on every response it returned for a path it
owned (api.common.security.csp.proxy_owns_content_security_policy: everything its matcher covers except the
stored-document routes), redirects, refusals and 503s included, and forwarded the same policy and nonce upstream as
request headers (`content-security-policy`, `x-nonce`), overwriting any the client sent, so the routes that render
their own HTML page read the nonce with request_csp_nonce. The static header rules deliberately carry no CSP for those
paths, so this is the only policy such a response gets.

`ProxyCspMiddleware` does the same for every API response: the path is spelled as Accounted's (api.auth.session_gate
accounted_api_path for the internal routes, the page-route paths as they are) before the matcher and the ownership
are asked, so the storage proxy and the inline document preview keep the policy they set themselves. FastAPI's own
development docs pages (/docs, /redoc) are not Accounted paths and are left alone. The SPA's document paths are not
served here; the edge stamps those (FOLLOWUPS, web_shell).
"""

import re

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.auth.service import proxy_csp_headers
from api.auth.session_gate import accounted_api_path, is_page_route_path
from api.common.security.csp import CSP_NONCE_HEADER, PROXY_MATCHER_EXCLUSIONS

# Accounted's proxy matcher: '/((?!<exclusions>).*)'.
_PROXY_MATCHER = re.compile(rf"^/(?!(?:{PROXY_MATCHER_EXCLUSIONS}))")
_FORWARDED = (CSP_NONCE_HEADER.encode("latin-1"), b"content-security-policy")


def proxy_matches(pathname: str) -> bool:
  """Whether Accounted's proxy ran for this (Accounted-spelled) path at all."""
  return _PROXY_MATCHER.match(pathname) is not None


def accounted_request_path(path: str) -> str:
  """The path Accounted's proxy saw for a request to this API path."""
  return path if is_page_route_path(path) else accounted_api_path(path)


def _fastapi_docs_paths(scope: Scope) -> set[str]:
  app = scope.get("app")
  return {p for p in (getattr(app, "docs_url", None), getattr(app, "redoc_url", None), getattr(app, "swagger_ui_oauth2_redirect_url", None)) if p}


class ProxyCspMiddleware:
  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return
    path: str = scope["path"]
    accounted_path = accounted_request_path(path)
    if path in _fastapi_docs_paths(scope) or not proxy_matches(accounted_path):
      await self.app(scope, receive, send)
      return
    response_headers, forwarded = proxy_csp_headers(accounted_path, {})
    policy = response_headers.get("content-security-policy")
    if policy is None:
      await self.app(scope, receive, send)
      return

    # Overwrite whatever the client sent, on the raw header list (repeated headers stay as they are).
    request_headers = [(k, v) for k, v in scope["headers"] if k.lower() not in _FORWARDED]
    request_headers.append((_FORWARDED[0], forwarded[CSP_NONCE_HEADER].encode("latin-1")))
    request_headers.append((_FORWARDED[1], policy.encode("latin-1")))
    scope = {**scope, "headers": request_headers}

    async def send_with_policy(message: Message) -> None:
      if message["type"] == "http.response.start":
        MutableHeaders(scope=message)["Content-Security-Policy"] = policy
      await send(message)

    await self.app(scope, receive, send_with_policy)
