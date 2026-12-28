"""The cross-tab company guard's two headers pass CORS (reports.web.01, CompanyTabSync).

The web app labels every request with the company its tab shows (X-Tab-Company-Id) and reads the company the API acted
on off the answer (X-Active-Company-Id). Accounted's routes were same-origin; Fortknox's are not.
"""

import httpx
import pytest
from api.app import configure_cors
from api.companies.tab_guard import ACTIVE_COMPANY_HEADER, TAB_COMPANY_HEADER
from api.settings import settings
from fastapi import FastAPI


async def ask(method: str, origin: str) -> httpx.Response:
  app = FastAPI()
  configure_cors(app)
  headers = {"Origin": origin}
  if method == "OPTIONS":
    headers |= {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": TAB_COMPANY_HEADER}
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as client:
    return await client.request(method, "/x", headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [True, False])
async def test_the_tab_headers_pass_from_a_configured_frontend_and_the_development_wildcard(monkeypatch: pytest.MonkeyPatch, configured: bool) -> None:
  origin = "https://app.fortknox.test"
  monkeypatch.setattr(settings, "CORS_ORIGINS", [origin] if configured else [])
  monkeypatch.setattr(type(settings), "is_development", lambda self: not configured)

  preflight = await ask("OPTIONS", origin)
  assert preflight.status_code == 200
  assert TAB_COMPANY_HEADER.lower() in preflight.headers["access-control-allow-headers"].lower()

  answer = await ask("GET", origin)
  assert ACTIVE_COMPANY_HEADER.lower() in answer.headers["access-control-expose-headers"].lower()
