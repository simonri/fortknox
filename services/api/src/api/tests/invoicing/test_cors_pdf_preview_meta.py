"""The API exposes the invoice PDF preview's meta headers to the web app cross-origin (invoicing.web.04).

Accounted's editor fetched POST /api/invoices/preview-pdf same-origin and read X-Invoice-Page-Count, -Qr, -Missing and
-Exchange-Rate(-Date) off the response (readPdfPreviewMeta). Fortknox's web app calls the API cross-origin, where a
browser hides every header CORS does not expose, so both CORS configs list them.
"""

import httpx
import pytest
from api.app import configure_cors
from api.settings import settings
from fastapi import FastAPI
from fastapi.responses import Response

META = {
  "X-Invoice-Page-Count": "1",
  "X-Invoice-Qr": "bank_app",
  "X-Invoice-Missing": "payee",
  "X-Invoice-Exchange-Rate": "11.25",
  "X-Invoice-Exchange-Rate-Date": "2026-05-01",
}


def build_app() -> FastAPI:
  app = FastAPI()

  @app.post("/invoices/preview-pdf")
  async def preview() -> Response:
    return Response(b"%PDF", media_type="application/pdf", headers=META)

  configure_cors(app)
  return app


async def post_preview(origin: str) -> httpx.Response:
  transport = httpx.ASGITransport(app=build_app())
  async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
    return await client.post("/invoices/preview-pdf", headers={"Origin": origin})


def exposed(response: httpx.Response) -> set[str]:
  return {name.strip().lower() for name in response.headers["access-control-expose-headers"].split(",")}


@pytest.mark.asyncio
async def test_a_configured_frontend_can_read_the_preview_meta(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://app.fortknox.test"])
  response = await post_preview("https://app.fortknox.test")
  assert {name.lower() for name in META} <= exposed(response)
  assert {"x-request-id", "content-disposition"} <= exposed(response)


@pytest.mark.asyncio
async def test_the_development_wildcard_exposes_it_too(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CORS_ORIGINS", [])
  monkeypatch.setattr(type(settings), "is_development", lambda self: True)
  response = await post_preview("http://elsewhere.test")
  assert {name.lower() for name in META} <= exposed(response)
