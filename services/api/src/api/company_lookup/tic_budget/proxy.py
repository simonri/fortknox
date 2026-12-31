"""Request headers for the TIC company-data proxy, FORTKNOX_TIC_API_PROXY_URL (port of src/lib/tic-budget/proxy.ts).

The proxy adds the Lens API key, so anyone who knows its URL spends our quota. With FORTKNOX_TIC_API_PROXY_SECRET set, every request
carries it, and the proxy (not in this repository) can refuse requests without it."""

from typing import Final

from api.common.zod import js_trim
from api.settings import settings

TIC_PROXY_SECRET_HEADER: Final = "x-proxy-secret"


def tic_proxy_headers() -> dict[str, str]:
  headers = {"Accept": "application/json"}
  secret = js_trim(settings.TIC_API_PROXY_SECRET)
  if secret:
    headers[TIC_PROXY_SECRET_HEADER] = secret
  return headers
