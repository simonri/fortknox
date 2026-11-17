"""The API exposes Content-Disposition to the web app cross-origin (bookkeeping.web.02 openApiFile).

Accounted linked to its file routes same-origin, so the browser saved an attachment under the route's filename and
showed an inline PDF in a tab. Fortknox's web app fetches those routes cross-origin with a bearer token, and
openApiFile picks attachment or inline from Content-Disposition; a browser hides any header CORS does not expose, so
both CORS configs (the configured frontends and the development wildcard) list it, as they list X-Request-Id.
"""

import httpx
import pytest
from api.app import configure_cors
from api.settings import settings
from fastapi import FastAPI
from fastapi.responses import Response

DISPOSITION = 'attachment; filename="NE_SRU_5560000000_2025.zip"'


def build_app() -> FastAPI:
  app = FastAPI()

  @app.get("/file")
  async def file() -> Response:
    return Response(b"PK", media_type="application/zip", headers={"Content-Disposition": DISPOSITION})

  configure_cors(app)
  return app


async def get_file(origin: str) -> httpx.Response:
  transport = httpx.ASGITransport(app=build_app())
  async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
    return await client.get("/file", headers={"Origin": origin})


def exposed(response: httpx.Response) -> list[str]:
  return [name.strip().lower() for name in response.headers["access-control-expose-headers"].split(",")]


@pytest.mark.asyncio
async def test_a_configured_frontend_can_read_the_content_disposition(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.fortknox.test"])
  response = await get_file("https://app.fortknox.test")
  assert response.headers["access-control-allow-origin"] == "https://app.fortknox.test"
  assert "content-disposition" in exposed(response)
  assert "x-request-id" in exposed(response)
  assert response.headers["content-disposition"] == DISPOSITION


@pytest.mark.asyncio
async def test_the_development_wildcard_exposes_it_too(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CORS_ORIGINS", [])
  monkeypatch.setattr(type(settings), "is_development", lambda self: True)
  response = await get_file("http://elsewhere.test")
  assert response.headers["access-control-allow-origin"] == "*"
  assert "content-disposition" in exposed(response)
