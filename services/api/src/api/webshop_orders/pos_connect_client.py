"""The ledger's one adapter for the POS sales capability: Accounted Connect's `pos` family (port of
src/lib/pos-sales/connect-client.ts). Provider code lives only in Connect, so there is no direct adapter: without a connector key
the capability is simply unavailable, which every caller reports as such.

Same transport rules as the Peppol connector transport (api.invoices.transports.connector): the key travels as a bearer token, so
the origin must be https; the body is read inside the timeout; every answer is validated against the contract before it is used.
"""

import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.js_json import js_stringify, js_to_number, json_parse
from api.common.whatwg_url import url_hostname, url_parses, url_protocol
from api.common.zod import safe_parse
from api.mcp import service as connect
from api.mcp.connect_pos_contract import POS_SALES_BASE_PATH, POS_SALES_OPERATIONS, ConnectorErrorSchema, PosSalesOperation, parse_pos_answer

# Codes this adapter adds for failures the service envelope cannot carry.
POS_CONNECT_UNCONFIGURED = "POS_CONNECT_UNCONFIGURED"
POS_CONNECT_UNREACHABLE = "POS_CONNECT_UNREACHABLE"
POS_CONNECT_PROTOCOL_ERROR = "POS_CONNECT_PROTOCOL_ERROR"


class PosConnectError(Exception):
  name = "PosConnectError"

  def __init__(self, message: str, *, code: str, retryable: bool, status: int | None = None, retry_after_sec: int | None = None) -> None:
    super().__init__(message)
    self.code = code
    self.status = status
    self.retryable = retryable
    self.retry_after_sec = retry_after_sec


_TIMEOUT_MS: dict[PosSalesOperation, int] = {"venues": 20_000, "connect": 20_000, "day": 65_000, "disconnect": 20_000}
"""Connect's route allows 60 s for a day (the provider gets 45 s of it); the ledger waits a little longer."""


@dataclass(frozen=True, slots=True)
class PosConnectDeps:
  """Overrides for tests. `config` takes effect when `configured` is set, so None can mean "no key"."""

  fetch: Callable[[str, Any], Awaitable[httpx.Response]] | None = None
  config: Mapping[str, str] | None = None
  configured: bool = False

  def connector(self) -> Mapping[str, str] | None:
    return self.config if self.configured else connect.get_connector_config()


_LIVE = PosConnectDeps()


def is_pos_connect_configured(deps: PosConnectDeps = _LIVE) -> bool:
  return deps.connector() is not None


def _retry_after(response: httpx.Response) -> int | None:
  header = response.headers.get("retry-after")
  if not header:
    return None
  seconds = js_to_number(header)
  return math.ceil(seconds) if math.isfinite(seconds) and seconds >= 0 else None


def _url(config: Mapping[str, str], operation: PosSalesOperation) -> str:
  url = f"{config['baseUrl'].rstrip('/')}{POS_SALES_BASE_PATH}{POS_SALES_OPERATIONS[operation].path}"
  if not url_parses(url):
    raise PosConnectError("Invalid connector URL", code=POS_CONNECT_UNCONFIGURED, retryable=False)
  loopback = url_hostname(url) in ("localhost", "127.0.0.1", "[::1]")
  if url_protocol(url) != "https:" and not (url_protocol(url) == "http:" and loopback):
    raise PosConnectError("The connector URL must be https", code=POS_CONNECT_UNCONFIGURED, retryable=False)
  return url


def _refusal(response: httpx.Response, answer: Any) -> PosConnectError:
  envelope = safe_parse(ConnectorErrorSchema, answer)
  status = response.status_code
  code = envelope.data.code if envelope.success else f"HTTP_{status}"
  told = envelope.data.retryable if envelope.success else None
  return PosConnectError(
    f"Connect answered {status} ({code})",
    code=code,
    status=status,
    retryable=told if isinstance(told, bool) else status == 429 or status >= 500,
    retry_after_sec=_retry_after(response),
  )


async def _call(operation: PosSalesOperation, body: Mapping[str, Any], *, company_id: Any, handle: str | None = None, deps: PosConnectDeps) -> Any:
  config = deps.connector()
  if config is None:
    raise PosConnectError("No connector key on this installation", code=POS_CONNECT_UNCONFIGURED, retryable=False)
  url = _url(config, operation)
  headers = {
    "Authorization": f"Bearer {config['key']}",
    "Content-Type": "application/json",
    "Accept": "application/json",
    connect.CONNECTOR_COMPANY_HEADER: str(company_id),
  }
  if handle:
    headers[connect.CONNECTOR_CONNECTION_HEADER] = handle
  try:
    response = await (deps.fetch or fetch_module.fetch)(
      url,
      {
        "method": POS_SALES_OPERATIONS[operation].method,
        "signal": AbortSignal.timeout(_TIMEOUT_MS[operation]),
        "redirect": "error",
        "headers": headers,
        "body": js_stringify(dict(body)),
      },
    )
    content = await response.aread()
  except Exception as err:
    raise PosConnectError("Connect could not be reached", code=POS_CONNECT_UNREACHABLE, retryable=True) from err
  try:
    answer = json_parse(content) if content else None
  except (ValueError, RecursionError):
    answer = None
  if not response.is_success:
    raise _refusal(response, answer)
  parsed = parse_pos_answer(operation, answer)
  if not parsed.success:
    raise PosConnectError(f"Connect answered {operation} in an unexpected shape", code=POS_CONNECT_PROTOCOL_ERROR, status=response.status_code, retryable=False)
  return parsed.data


async def list_pos_venues(company_id: Any, org_number: str, deps: PosConnectDeps = _LIVE) -> dict[str, Any]:
  return await _call("venues", {"orgNumber": org_number}, company_id=company_id, deps=deps)


async def connect_pos_venue(company_id: Any, *, provider: str, venue_ref: str, org_number: str, deps: PosConnectDeps = _LIVE) -> dict[str, Any]:
  return await _call("connect", {"provider": provider, "venueRef": venue_ref, "orgNumber": org_number}, company_id=company_id, deps=deps)


async def fetch_pos_day(company_id: Any, handle: str, business_date: str, deps: PosConnectDeps = _LIVE) -> dict[str, Any]:
  return await _call("day", {"businessDate": business_date}, company_id=company_id, handle=handle, deps=deps)


async def disconnect_pos_connection(company_id: Any, handle: str, deps: PosConnectDeps = _LIVE) -> dict[str, Any]:
  return await _call("disconnect", {}, company_id=company_id, handle=handle, deps=deps)


POS_ACTION_REQUIRED_CODES = frozenset(
  {
    POS_CONNECT_UNCONFIGURED,
    "CONNECTOR_POS_PROVIDER_ACCESS_DENIED",
    "CONNECTOR_POS_VENUE_NOT_GRANTED",
    "CONNECTOR_CONNECTION_NOT_OWNED",
    "CONNECTOR_SCOPE_MISSING",
    "CONNECTOR_KEY_INVALID",
    "CONNECTOR_KEY_MISSING",
    "CONNECTOR_KEY_SUSPENDED",
  }
)
"""Codes after which calling again cannot help until a person acts: the provider has not opened the venue, the grant is gone, the
key lost its scope or was revoked, or the installation has no key."""
