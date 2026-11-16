"""The CSP half of src/proxy.ts on the API's responses (api.auth.proxy_csp.ProxyCspMiddleware, which runs
api.auth.service.proxy_csp_headers): every response of a path Accounted's proxy owned carries a fresh nonce policy,
redirects and refusals included, and the route sees the same nonce and policy as request headers, whatever the client
sent. The stored-document routes keep their own policy; paths outside the proxy matcher get nothing."""

import re
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from api.auth.proxy_csp import ProxyCspMiddleware, accounted_request_path, proxy_matches
from api.common.security.csp import CSP_NONCE_HEADER, request_csp_nonce
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

pytestmark = pytest.mark.asyncio

NONCE_RE = re.compile(r"'nonce-([^']+)'")
DOCUMENT_POLICY = "default-src 'none'; sandbox"


def nonce_of(policy: str) -> str | None:
  match = NONCE_RE.search(policy)
  return match.group(1) if match else None


def mini_app() -> FastAPI:
  app = FastAPI(docs_url="/docs", redoc_url="/redoc")
  app.add_middleware(ProxyCspMiddleware)

  @app.get("/mcp-oauth/authorize")
  async def authorize(request: Request) -> HTMLResponse:
    # Renders its own HTML page with the forwarded nonce, as Accounted's authorize route did.
    nonce = request_csp_nonce(request.headers)
    return HTMLResponse(
      f'<script nonce="{nonce}"></script>',
      headers={"x-seen-nonce": request.headers.get(CSP_NONCE_HEADER, ""), "x-seen-policy": request.headers.get("content-security-policy", "")},
    )

  @app.get("/auth/callback")
  async def callback() -> RedirectResponse:
    return RedirectResponse("/login", status_code=307)

  @app.get("/user/preferences")
  async def refused() -> JSONResponse:
    return JSONResponse({"error": "MFA-verifiering krävs."}, status_code=403)

  @app.get("/storage/{path:path}")
  async def storage(path: str) -> Response:
    return Response(b"%PDF", media_type="application/pdf", headers={"Content-Security-Policy": DOCUMENT_POLICY})

  @app.get("/documents/{doc_id}/inline")
  async def inline(doc_id: str) -> Response:
    return Response(b"%PDF", media_type="application/pdf", headers={"Content-Security-Policy": DOCUMENT_POLICY})

  @app.get("/.well-known/oauth-protected-resource")
  async def well_known() -> JSONResponse:
    return JSONResponse({})

  return app


@pytest_asyncio.fixture
async def csp_client() -> AsyncIterator[httpx.AsyncClient]:
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mini_app()), base_url="http://test") as c:
    yield c


class TestStampsTheProxyOwnedPaths:
  async def test_an_html_route_gets_the_nonce_policy_and_sees_the_same_nonce_upstream(self, csp_client: httpx.AsyncClient) -> None:
    res = await csp_client.get("/mcp-oauth/authorize")
    policy = res.headers["content-security-policy"]
    nonce = nonce_of(policy)
    assert nonce is not None
    assert res.headers["x-seen-nonce"] == nonce
    assert res.headers["x-seen-policy"] == policy
    assert f'nonce="{nonce}"' in res.text

  async def test_a_fresh_nonce_per_request(self, csp_client: httpx.AsyncClient) -> None:
    nonces = {nonce_of((await csp_client.get("/mcp-oauth/authorize")).headers["content-security-policy"]) for _ in range(5)}
    assert len(nonces) == 5

  async def test_overwrites_a_client_sent_nonce_and_policy(self, csp_client: httpx.AsyncClient) -> None:
    res = await csp_client.get(
      "/mcp-oauth/authorize", headers={CSP_NONCE_HEADER: "attacker-chosen", "content-security-policy": "script-src 'nonce-attacker-chosen'"}
    )
    nonce = nonce_of(res.headers["content-security-policy"])
    assert nonce != "attacker-chosen"
    assert res.headers["x-seen-nonce"] == nonce
    assert "attacker-chosen" not in res.headers["x-seen-policy"]

  async def test_redirects_and_refusals_carry_it_too(self, csp_client: httpx.AsyncClient) -> None:
    redirect = await csp_client.get("/auth/callback")
    assert redirect.status_code == 307
    assert nonce_of(redirect.headers["content-security-policy"]) is not None
    refused = await csp_client.get("/user/preferences")
    assert refused.status_code == 403
    assert nonce_of(refused.headers["content-security-policy"]) is not None


class TestLeavesOtherPathsAlone:
  async def test_the_document_routes_keep_their_own_policy(self, csp_client: httpx.AsyncClient) -> None:
    assert (await csp_client.get("/storage/documents/co/u/a.pdf")).headers.get_list("content-security-policy") == [DOCUMENT_POLICY]
    assert (await csp_client.get("/documents/abc/inline")).headers.get_list("content-security-policy") == [DOCUMENT_POLICY]

  async def test_paths_outside_the_proxy_matcher_get_none(self, csp_client: httpx.AsyncClient) -> None:
    assert "content-security-policy" not in (await csp_client.get("/.well-known/oauth-protected-resource")).headers

  async def test_fastapis_development_docs_get_none(self, csp_client: httpx.AsyncClient) -> None:
    assert "content-security-policy" not in (await csp_client.get("/docs")).headers
    assert "content-security-policy" not in (await csp_client.get("/redoc")).headers


class TestPathSpelling:
  def test_asks_about_the_path_accounted_saw(self) -> None:
    assert accounted_request_path("/storage/x") == "/api/storage/x"
    assert accounted_request_path("/documents/1/inline") == "/api/documents/1/inline"
    assert accounted_request_path("/mcp-oauth/authorize") == "/api/mcp-oauth/authorize"
    assert accounted_request_path("/auth/callback") == "/auth/callback"
    assert accounted_request_path("/.well-known/openid-configuration") == "/.well-known/openid-configuration"
    assert proxy_matches("/login") is True
    assert proxy_matches("/api/mcp-oauth/authorize") is True
    assert proxy_matches("/.well-known/x") is False
    assert proxy_matches("/openapi.json") is False


class TestTheRealApp:
  async def test_the_app_stamps_its_responses_and_its_gate_refusals(self, client: httpx.AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.auth.schemas import UserInfo
    from api.common.route_context import request_user
    from api.settings import settings

    assert nonce_of((await client.get("/version")).headers["content-security-policy"]) is not None
    monkeypatch.setattr(settings, "SELF_HOSTED", "")
    previous = app.dependency_overrides[request_user]
    app.dependency_overrides[request_user] = lambda: UserInfo(sub="auth0|csp-user", email="csp@example.com", aal="aal1", has_verified_factor=True)
    try:
      refused = await client.get("/user/preferences")
    finally:
      app.dependency_overrides[request_user] = previous
    assert refused.status_code == 403
    assert nonce_of(refused.headers["content-security-policy"]) is not None
