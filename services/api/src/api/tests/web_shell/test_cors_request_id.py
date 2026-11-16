"""The API exposes X-Request-Id to the web app cross-origin (web_shell.web.03 useErrorToast).

Accounted's routes were same-origin, so useErrorToast read X-Request-Id off every route response (withRouteContext
set it) and showed it as "Felreferens". Fortknox's web app calls the API cross-origin, where a browser hides any
header CORS does not expose, so both CORS configs (the configured frontends and the development wildcard) list it.
"""

import httpx
import pytest
from api.app import configure_cors
from api.settings import settings
from fastapi import FastAPI
from fastapi.responses import JSONResponse


def build_app() -> FastAPI:
  app = FastAPI()

  @app.get("/boom")
  async def boom() -> JSONResponse:
    return JSONResponse({"detail": "boom"}, status_code=500, headers={"X-Request-Id": "req_1"})

  configure_cors(app)
  return app


async def get_boom(origin: str) -> httpx.Response:
  transport = httpx.ASGITransport(app=build_app())
  async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
    return await client.get("/boom", headers={"Origin": origin})


@pytest.mark.asyncio
async def test_a_configured_frontend_can_read_the_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.fortknox.test"])
  response = await get_boom("https://app.fortknox.test")
  assert response.headers["access-control-allow-origin"] == "https://app.fortknox.test"
  assert "x-request-id" in response.headers["access-control-expose-headers"].lower()
  assert response.headers["x-request-id"] == "req_1"


@pytest.mark.asyncio
async def test_the_development_wildcard_exposes_it_too(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CORS_ORIGINS", [])
  monkeypatch.setattr(type(settings), "is_development", lambda self: True)
  response = await get_boom("http://elsewhere.test")
  assert response.headers["access-control-allow-origin"] == "*"
  assert "x-request-id" in response.headers["access-control-expose-headers"].lower()
