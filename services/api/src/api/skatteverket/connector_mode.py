"""The Skatteverket module through the connector broker instead of against Skatteverket directly
(src/extensions/general/skatteverket/lib/connector-mode.ts).

Active only when `skatteverket_connector_mode()` answers: the instance has a connector key and no Skatteverket credentials
of its own. The broker builds the authorize URL, exchanges and refreshes with its own client secret, and returns the tokens
for this instance to store; a data call sends the user's bearer in its own header and the connector key as the
Authorization, and the broker adds the gateway headers."""

from typing import Any, Literal

from api.common.fetch_with_timeout import OAUTH_TIMEOUT_MS, SKATTEVERKET_EXCHANGE_TIMEOUT_MS, FetchWithTimeoutOptions, fetch_with_timeout
from api.common.js_json import js_stringify, json_parse
from api.mcp.service import connector_headers
from api.settings import settings

type SkvConnectorService = Literal["moms", "skattekonto", "agd-inlamning", "agd-period"]

_HOSTS = ("https://api.test.skatteverket.se", "https://api.skatteverket.se")
_SERVICES: tuple[tuple[SkvConnectorService, str, str], ...] = (
  ("moms", "SKATTEVERKET_API_BASE_URL", "/momsdeklaration/v1"),
  ("skattekonto", "SKATTEVERKET_SKATTEKONTO_API_BASE_URL", "/beskattning/skattekonto/v2"),
  ("agd-inlamning", "SKATTEVERKET_AGD_INLAMNING_API_BASE_URL", "/arbetsgivardeklaration/inlamning/v1"),
  ("agd-period", "SKATTEVERKET_AGD_PERIOD_API_BASE_URL", "/arbetsgivardeklaration/hanteraredovisningsperiod/v1"),
)


def base_url_to_service(base_url: str) -> SkvConnectorService:
  """A client's base URL as the proxy's service segment. Raises on an unmapped base: proxying to the wrong API would file
  against the wrong service."""
  normalized = base_url.rstrip("/")
  for service, setting, path in _SERVICES:
    configured = getattr(settings, setting).rstrip("/")
    if (configured and configured == normalized) or normalized in [f"{host}{path}" for host in _HOSTS]:
      return service
  raise ValueError(f"Okänd Skatteverket-tjänst för connector-läget: {base_url}. Bastjänsten måste vara en av moms, skattekonto, agd-inlamning, agd-period.")


def parse_connector_code(body: str) -> str | None:
  """The broker's code in an error body; None for an upstream answer passed through."""
  try:
    parsed = json_parse(body)
  except (ValueError, RecursionError):
    return None
  code = parsed.get("code") if isinstance(parsed, dict) else None
  return code if isinstance(code, str) and code.startswith("CONNECTOR_") else None


async def _post(connector: dict[str, str], path: str, body: dict[str, Any], timeout_ms: int, description: str) -> Any:
  # redirect 'error': a followed 307/308 would resend the connector key (and the code or refresh token) to its target.
  response = await fetch_with_timeout(
    f"{connector['baseUrl']}{path}",
    {
      "method": "POST",
      "headers": {**connector_headers(key=connector["key"]), "Content-Type": "application/json"},
      "redirect": "error",
      "body": js_stringify(body),
    },
    FetchWithTimeoutOptions(timeout_ms=timeout_ms, description=description),
  )
  await response.aread()
  return response


async def start_connector_authorization(
  connector: dict[str, str], *, company_ref: str, return_url: str, state: str, code_challenge: str, scope: str | None = None
) -> dict[str, str]:
  """Ask the broker to start a BankID consent. Answers `{authorizeUrl, redirectUri, connectorState}`; the broker's callback
  sends the browser back here with the code, which the instance exchanges through the broker with its own PKCE verifier."""
  body = {"company_ref": company_ref, "return_url": return_url, "state": state, "code_challenge": code_challenge}
  response = await _post(connector, "/oauth/authorize-url", {**body, **({"scope": scope} if scope else {})}, OAUTH_TIMEOUT_MS, "Connector authorize-url")
  if not response.is_success:
    raise RuntimeError(f"Connector authorize-url failed ({response.status_code}): {response.text}")
  data = _data(json_parse(response.text))
  if not data.get("authorize_url") or not data.get("redirect_uri") or not data.get("connector_state"):
    raise RuntimeError("Connector authorize-url: oväntat svar från brokern")
  return {"authorizeUrl": data["authorize_url"], "redirectUri": data["redirect_uri"], "connectorState": data["connector_state"]}


def _data(parsed: Any) -> dict[str, Any]:
  data = parsed.get("data") if isinstance(parsed, dict) else None
  return data if isinstance(data, dict) else {}


async def _connector_token_request(connector: dict[str, str], body: dict[str, str], description: str, timeout_ms: int) -> dict[str, Any]:
  response = await _post(connector, "/oauth/token", body, timeout_ms, description)
  if not response.is_success:
    # Status and body, so the client's dead-refresh-token classifier can match the broker's dialect.
    raise RuntimeError(f"Skatteverket token {description} failed ({response.status_code}): {response.text}")
  data = _data(json_parse(response.text))
  if not data.get("access_token"):
    raise RuntimeError(f"Skatteverket token {description}: oväntat svar från brokern")
  return data


async def exchange_connector_code(
  connector: dict[str, str], *, code: str, redirect_uri: str, connector_state: str, code_verifier: str | None = None
) -> dict[str, Any]:
  body = {
    "grant_type": "authorization_code",
    "code": code,
    "redirect_uri": redirect_uri,
    **({"code_verifier": code_verifier} if code_verifier else {}),
    "connector_state": connector_state,
  }
  return await _connector_token_request(connector, body, "exchange", SKATTEVERKET_EXCHANGE_TIMEOUT_MS)


async def refresh_connector_token(connector: dict[str, str], refresh_token: str) -> dict[str, Any]:
  return await _connector_token_request(connector, {"grant_type": "refresh_token", "refresh_token": refresh_token}, "refresh", OAUTH_TIMEOUT_MS)
