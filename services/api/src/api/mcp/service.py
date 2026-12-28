"""Stubs for the hosted-connector helpers (src/lib/connect/*, owned by mcp) that other modules call before mcp lands
(PLAN 4.10). Each raises PortStub until the mcp executor ports it."""

from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies.own_credentials import has_own_skatteverket_credentials
from api.settings import settings

_config_log = create_logger("connect/config")


def bank_connector_mode(company_id: str | None = None) -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts bankConnectorMode: `{baseUrl, key}` of the hosted Accounted Connect bank
  proxy when this instance has no Enable Banking credentials of its own (or the company is a canary), else None."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:bankConnectorMode")


DEFAULT_CONNECT_BASE_URL = "https://connect.accounted.se"
"""src/lib/connect/contract.ts DEFAULT_CONNECT_BASE_URL. Owner value (RULINGS 1)."""


def get_connector_config() -> dict[str, str] | None:
  """src/lib/connect/instance/config.ts getConnectorConfig: `{key, baseUrl}` of the connector service, or None without a
  connector key. The key rides as a Bearer header, so a URL that is not https (http only for loopback) disables the
  connector; userinfo, query and fragment never survive. Ported ahead by skatteverket.api.01."""
  key = settings.CONNECTOR_KEY.strip()
  if not key:
    return None
  raw = (settings.CONNECT_URL.strip() or DEFAULT_CONNECT_BASE_URL).rstrip("/")
  try:
    url = urlsplit(raw)
    host, port = url.hostname, url.port
  except ValueError:
    host = port = None
  if not host or not url.scheme:
    _config_log.warn("GNUBOK_CONNECT_URL is not a valid URL; connector disabled", {"value": raw})
    return None
  if url.scheme != "https" and not (url.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
    _config_log.warn("GNUBOK_CONNECT_URL must be https (http only for loopback); connector disabled", {"protocol": f"{url.scheme}:", "host": host})
    return None
  shown = f"[{host}]" if ":" in host else host
  suffix = "" if port is None or port == {"https": 443, "http": 80}[url.scheme] else f":{port}"
  base_url = f"{url.scheme}://{shown}{suffix}{url.path.rstrip('/')}"
  if base_url != raw:
    _config_log.warn("GNUBOK_CONNECT_URL normalized to origin + path (userinfo/query/fragment stripped)", {"baseUrl": base_url})
  return {"key": key, "baseUrl": base_url}


def skatteverket_connector_mode(company_id: str | None = None) -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts skatteverketConnectorMode: `{baseUrl, key}` of the hosted Skatteverket proxy when
  this installation has a connector key and no Skatteverket credentials of its own, or the company is a canary; else
  None. Callers without a company (OAuth, environment reporting) get the plain rule. Ported ahead by
  skatteverket.api.01: every Skatteverket call asks it."""
  config = get_connector_config()
  if config is None:
    return None
  canaries = {part.strip() for part in settings.CONNECT_SKV_CANARY_COMPANIES.split(",") if part.strip()}
  if has_own_skatteverket_credentials() and not (company_id and company_id in canaries):
    return None
  return {"baseUrl": f"{config['baseUrl']}/api/connect/skv", "key": config["key"]}


def delivery_connector_mode() -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts deliveryConnectorMode: `{baseUrl, key}` of the service's delivery family
  (`<connect url>/api/connect/delivery`) when this installation has a connector key, else None. Ported ahead by
  invoicing.api.23 (invoices.distribution_adapters)."""
  config = get_connector_config()
  if config is None:
    return None
  return {"baseUrl": f"{config['baseUrl']}/api/connect/delivery", "key": config["key"]}


CONNECTOR_UPSTREAM_AUTH_HEADER = "X-Connector-Upstream-Authorization"
"""src/lib/connect/instance/upstreams.ts: the header the user's Skatteverket bearer rides in. Owner value (RULINGS 1)."""

CONNECTOR_UPSTREAM_CONTENT_TYPE_HEADER = "X-Connector-Upstream-Content-Type"
"""src/lib/connect/instance/upstreams.ts. Owner value (RULINGS 1)."""

CONNECTOR_COMPANY_HEADER = "X-Connector-Company"
"""src/lib/connect/instance/upstreams.ts CONNECTOR_COMPANY_HEADER: the header naming the company an Enable Banking
authorization is for, sent to the hosted bank proxy in connector mode (it meters the per-company quota). Owner value
(RULINGS 1) for banking.api.03's startAuthorization."""

CONNECTOR_CONNECTION_HEADER = "X-Connector-Connection"
"""packages/connect-contract/src/index.ts CONNECTOR_HEADERS.connection. Owner value (RULINGS 1)."""

CONTRACT_VERSION_HEADER = "X-Connect-Contract-Version"
"""packages/connect-contract/src/index.ts CONNECTOR_HEADERS.contractVersion. Owner value (RULINGS 1)."""

CONTRACT_VERSION = "2026-10-17"
"""packages/connect-contract/src/index.ts CONTRACT_VERSION: the wire contract this installation speaks. Owner value
(RULINGS 1)."""


def connector_headers(*, key: str, company_id: str | None = None, connection_handle: str | None = None, json: bool = False) -> dict[str, str]:
  """src/lib/connect/instance/connector-fetch.ts connectorHeaders: authorization, contract version and, when given, the
  JSON, company and connection headers. Ported ahead for banking.delta.07's connector-mode sync (sync.ts)."""
  headers = {"Authorization": f"Bearer {key}", CONTRACT_VERSION_HEADER: CONTRACT_VERSION}
  if json:
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "application/json"
  if company_id:
    headers[CONNECTOR_COMPANY_HEADER] = company_id
  if connection_handle:
    headers[CONNECTOR_CONNECTION_HEADER] = connection_handle
  return headers


CONNECTOR_UNREACHABLE_CODE = "CONNECTOR_UNREACHABLE"
"""src/lib/connect/instance/connector-error.ts CONNECTOR_UNREACHABLE_CODE: no answer arrived. Owner value (RULINGS 1)."""

CONNECTOR_REQUEST_INVALID_CODE = "CONNECTOR_REQUEST_INVALID"
"""src/lib/connect/instance/connector-error.ts CONNECTOR_REQUEST_INVALID_CODE: the request breaks the contract and was not sent.
Owner value (RULINGS 1) for invoicing.api.15's fake collections adapter."""


class ConnectorCallError(Exception):
  """src/lib/connect/instance/connector-error.ts ConnectorCallError: a failed call to Accounted Connect. `code` is the
  service's own, `HTTP_<status>` for an answer without its envelope, or an adapter-side code. Owner class (RULINGS 1) for
  banking.api.10's bank feed adapter."""

  def __init__(
    self,
    message: str,
    *,
    code: str,
    retryable: bool,
    detail: str | None = None,
    status: int | None = None,
    provider_code: str | None = None,
    retry_after_seconds: float | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.retryable = retryable
    self.detail = detail
    self.status = status
    self.provider_code = provider_code
    self.retry_after_seconds = retry_after_seconds


type AisOperation = Literal[
  "banks",
  "bank",
  "createConsent",
  "startConsentSigning",
  "pollConsentSigning",
  "consentStatus",
  "accounts",
  "balances",
  "syncTransactions",
  "revokeConsent",
]


class ConnectorOperationDef(TypedDict):
  method: Literal["GET", "POST", "PUT", "DELETE"]
  path: str
  company: bool


AIS_OPERATIONS: dict[AisOperation, ConnectorOperationDef] = {
  "banks": {"method": "POST", "path": "/banks", "company": True},
  "bank": {"method": "POST", "path": "/bank", "company": True},
  "createConsent": {"method": "POST", "path": "/consents", "company": True},
  "startConsentSigning": {"method": "POST", "path": "/consents/signings", "company": True},
  "pollConsentSigning": {"method": "POST", "path": "/consents/signings/poll", "company": True},
  "consentStatus": {"method": "POST", "path": "/consents/status", "company": True},
  "accounts": {"method": "POST", "path": "/accounts", "company": True},
  "balances": {"method": "POST", "path": "/accounts/balances", "company": True},
  "syncTransactions": {"method": "POST", "path": "/sync", "company": True},
  "revokeConsent": {"method": "POST", "path": "/consents/revoke", "company": True},
}
"""packages/connect-contract/src/index.ts AIS_OPERATIONS without its zod schemas: method, path under `/api/connect/ais` and
whether the company header is required. Owner value (RULINGS 1) for banking.api.10's bank feed adapter; the owner adds the
request and response schemas."""


def ais_connector_mode() -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts aisConnectorMode: `{baseUrl, key}` of the service's account information family
  (`<connect url>/api/connect/ais`) when this installation has a connector key, else None. Stub for banking.api.10."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:aisConnectorMode")


type PaymentsOperation = Literal[
  "bank",
  "verification",
  "startVerification",
  "createPayment",
  "paymentStatus",
  "cancelPayment",
  "createBasket",
  "basketStatus",
  "startSigning",
  "pollSigning",
  "lookupCreditor",
  "lookupGiroNumbers",
]

PAYMENTS_OPERATIONS: dict[PaymentsOperation, ConnectorOperationDef] = {
  "bank": {"method": "POST", "path": "/bank", "company": True},
  "verification": {"method": "POST", "path": "/verification", "company": True},
  "startVerification": {"method": "POST", "path": "/verification/start", "company": True},
  "createPayment": {"method": "POST", "path": "/payments", "company": True},
  "paymentStatus": {"method": "POST", "path": "/payments/status", "company": True},
  "cancelPayment": {"method": "POST", "path": "/payments/cancel", "company": True},
  "createBasket": {"method": "POST", "path": "/baskets", "company": True},
  "basketStatus": {"method": "POST", "path": "/baskets/status", "company": True},
  "startSigning": {"method": "POST", "path": "/signings", "company": True},
  "pollSigning": {"method": "POST", "path": "/signings/poll", "company": True},
  "lookupCreditor": {"method": "POST", "path": "/creditor-lookup", "company": True},
  "lookupGiroNumbers": {"method": "POST", "path": "/giro-numbers", "company": True},
}
"""packages/connect-contract/src/index.ts PAYMENTS_OPERATIONS without its zod schemas: method, path under
`/api/connect/payments` and whether the company header is required. Owner value (RULINGS 1) for banking.api.14's payments
adapter; the owner adds the request and response schemas."""

PAYMENTS_WRITE_OPERATIONS: frozenset[PaymentsOperation] = frozenset({"createPayment", "cancelPayment", "createBasket", "startSigning"})
"""packages/connect-contract/src/index.ts PAYMENTS_WRITE_OPERATIONS: the operations that carry an idempotency key and are never
sent to the provider twice. Owner value (RULINGS 1)."""


def payments_connector_mode() -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts paymentsConnectorMode: `{baseUrl, key}` of the service's payments family
  (`<connect url>/api/connect/payments`) when this installation has a connector key, else None. Stub for banking.api.14."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:paymentsConnectorMode")


def collections_connector_mode() -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts collectionsConnectorMode: `{baseUrl, key}` of the service's collections family
  (`<connect url>/api/connect/collections`) when this installation has a connector key, else None. Stub for
  invoicing.api.15's adapter registration."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:collectionsConnectorMode")


async def call_connector_operation(
  *,
  upstream: dict[str, str],
  operation: str,
  definition: ConnectorOperationDef,
  body: Any,
  timeout_ms: float,
  company_id: str | None = None,
  connection_handle: str | None = None,
  fetch: Any = None,
) -> Any:
  """src/lib/connect/instance/connector-fetch.ts callConnectorOperation: one whole round trip. `operation` names it in the
  errors (`ais.banks`), `definition` is its entry of the contract's operation table, `fetch` an api.common.fetch
  replacement. The request is checked against the contract before anything is sent, the answer parsed by it, and every
  failure is a ConnectorCallError. Stub for banking.api.10's bank feed adapter."""
  raise PortStub("src/lib/connect/instance/connector-fetch.ts:callConnectorOperation")


async def disconnect_bank_connection(session: AsyncSession, company_id: str, user_id: str, connection_id: str, expected_token: str) -> dict[str, Any]:
  """The `disconnect_bank_connection(p_company_id, p_user_id, p_connection_id, p_expected_token)` RPC (db_objects:
  mcp, python_service): under the company's cash-account lock, refuse a stale configuration token (PT409
  BANK_CONFIGURATION_CHANGED), an actor that is not a writer (42501 BANK_DISCONNECT_ACTOR_DENIED) or a missing
  connection (P0002 BANK_CONNECTION_NOT_FOUND); release the connection's cash rows (bank_connection_id and
  external_uid NULL) and mark it revoked (session_id, oauth_state, oauth_origin, authorization_id NULL). Returns
  `{connection_id, session_id, bank_name, released_cash_accounts}` with the session that was released. Stub for
  banking.api.03's retireBankConnection."""
  raise PortStub("function:disconnect_bank_connection")


def normalize_bank_transaction_code(value: Any) -> str | None:
  """packages/connect-contract/src/index.ts normalizeBankTransactionCode: a provider transaction code flattened to
  text (a trimmed string; an object's `code/sub_code`, else `code`, else `description`), None when it carries
  nothing. Stub for banking.api.04's convertTransaction."""
  raise PortStub("packages/connect-contract/src/index.ts:normalizeBankTransactionCode")


def safe_parse_bank_sync_response(value: Any) -> dict[str, Any]:
  """packages/connect-contract/src/index.ts `bankSyncResponseSchema.safeParse(value)`: `{"success": True, "data":
  {transactions: [NormalizedBankTransaction], raw_pages, skipped_pending, returned_min_booking_date,
  returned_max_booking_date, effective_date_from, pages}}` or `{"success": False, "issues": [{"path": [...],
  "message": str}]}`. Stub for banking.api.05's connector-mode sync (sync.ts fetchBookedViaConnector)."""
  raise PortStub("packages/connect-contract/src/index.ts:bankSyncResponseSchema")


def safe_parse_connector_error(value: Any) -> dict[str, Any]:
  """packages/connect-contract/src/index.ts `connectorErrorSchema.safeParse(value)`: `{"success": True, "data": {error,
  code, retryable?, detail?}}` or `{"success": False, "issues": [...]}`. Stub for banking.api.05's connector-mode sync."""
  raise PortStub("packages/connect-contract/src/index.ts:connectorErrorSchema")


def peppol_connector_mode() -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts peppolConnectorMode: `{baseUrl, key}` of the hosted Accounted Connect
  Peppol service (`<connect url>/api/connect/peppol`) when this instance has a connector key and no Qvalia partner keys
  of its own (hasOwnPeppolCredentials), else None. Stub for invoicing.api.13's transports registration."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:peppolConnectorMode")


type PeppolOperation = Literal["lookup", "submit", "status", "evidence", "register", "unregister", "inboundList", "inboundXml"]


class PeppolOperationDef(TypedDict):
  method: Literal["POST", "PUT", "DELETE"]
  path: str
  company: bool


PEPPOL_OPERATIONS: dict[PeppolOperation, PeppolOperationDef] = {
  "lookup": {"method": "POST", "path": "/lookup", "company": False},
  "submit": {"method": "POST", "path": "/submit", "company": True},
  "status": {"method": "POST", "path": "/status", "company": True},
  "evidence": {"method": "POST", "path": "/evidence", "company": True},
  "register": {"method": "PUT", "path": "/recipient", "company": True},
  "unregister": {"method": "DELETE", "path": "/recipient", "company": True},
  "inboundList": {"method": "POST", "path": "/inbound/list", "company": False},
  "inboundXml": {"method": "POST", "path": "/inbound/xml", "company": False},
}
"""packages/connect-contract/src/index.ts PEPPOL_OPERATIONS without its zod schemas: method, path under
`/api/connect/peppol` and whether the company header is required, per operation. Owner value (RULINGS 1) for
invoicing.api.13's connector transport; the response schemas are safe_parse_peppol_operation_response."""


def safe_parse_peppol_operation_response(operation: PeppolOperation, value: Any) -> dict[str, Any]:
  """packages/connect-contract/src/index.ts `PEPPOL_OPERATIONS[operation].response.safeParse(value)`: `{"success":
  True, "data": ...}` with the parsed (unknown keys stripped) camelCase JSON, or `{"success": False, "issues": [{"path":
  [...], "message": str}]}`. Stub for invoicing.api.13's connector transport."""
  raise PortStub("packages/connect-contract/src/index.ts:PEPPOL_OPERATIONS")


def has_signing_credentials() -> bool:
  """src/lib/connect/upstreams/enable-banking-jwt.ts hasSigningCredentials: both halves of an own Enable Banking client are
  set, the app id and the signing key. Ported ahead for banking.delta.08's authenticatedFetch."""
  app_id = settings.ENABLE_BANKING_APP_ID_PRODUCTION or settings.ENABLE_BANKING_APP_ID
  private_key = settings.ENABLE_BANKING_PRIVATE_KEY_PRODUCTION or settings.ENABLE_BANKING_PRIVATE_KEY
  return bool(app_id and private_key)


def get_authorization_header() -> str:
  """src/lib/connect/upstreams/enable-banking-jwt.ts getAuthorizationHeader: `Bearer <RS256 JWT>` for the Enable
  Banking API, minted from the app id and private key and cached until shortly before it expires."""
  raise PortStub("src/lib/connect/upstreams/enable-banking-jwt.ts:getAuthorizationHeader")


# --- src/lib/connect/hosted/state.ts (signed connector OAuth state) ---


def sign_connector_state(payload: dict[str, Any]) -> str:
  """state.ts signConnectorState: payload `{kid, svc, ret, st, cref}`; `ck1.<body>.<hmac>`."""
  raise PortStub("src/lib/connect/hosted/state.ts:signConnectorState")


def verify_connector_state(token: str) -> dict[str, Any]:
  """state.ts verifyConnectorState: `{ok: True, payload}` or `{ok: False, reason: 'malformed' | 'bad_signature' |
  'expired'}`."""
  raise PortStub("src/lib/connect/hosted/state.ts:verifyConnectorState")


def is_connector_state(state: str | None) -> bool:
  """state.ts isConnectorState: whether a raw upstream `state` is one of the signed connector states (`ck1.`)."""
  raise PortStub("src/lib/connect/hosted/state.ts:isConnectorState")


async def execute_gnubok_tool(session: AsyncSession, name: str, args: dict[str, Any], company_id: str, user_id: str, actor: dict[str, Any]) -> dict[str, Any]:
  """src/extensions/general/mcp-server/server.ts `tools.find((t) => t.name === name).execute(args, companyId, userId,
  supabase, actor)`: run one gnubok_* tool of the registry. Stub (PLAN 4.10), needed by platform.tests.07 (grants exit
  check, gnubok_categorize_transaction)."""
  raise PortStub("src/extensions/general/mcp-server/server.ts:tools")


async def apply_grant_door(
  session: AsyncSession,
  staged: dict[str, Any],
  *,
  tool_name: str,
  tool_args: dict[str, Any],
  company_id: str,
  user_id: str,
  actor: dict[str, Any],
) -> dict[str, Any]:
  """src/extensions/general/mcp-server/grant-door.ts applyGrantDoor: the dispatcher's grant door over a staged tool
  result (books it at once under a matching company grant, else leaves it for a person). Stub (PLAN 4.10), needed by
  platform.tests.07 (grants exit check)."""
  raise PortStub("src/extensions/general/mcp-server/grant-door.ts:applyGrantDoor")


class RefreshRotation(TypedDict):
  """One row of rotate_mcp_refresh_token(_for_client): `outcome` ('rotated', 'replayed', 'reuse_revoked', 'revoked',
  'client_auth_required', ...), the grant's scopes on success and the grant (api_keys row) it concerns."""

  outcome: str
  scopes: list[str] | None
  api_key_id: str | None


async def rotate_mcp_refresh_token(
  session: AsyncSession, presented_hash: str, new_refresh_hash: str, new_key_hash: str, new_key_prefix: str, grace_seconds: int
) -> RefreshRotation:
  """The `rotate_mcp_refresh_token(...)` RPC (db_objects: mcp, python_service): the call of a request without client
  credentials, rotate_mcp_refresh_token_for_client with no client_id and secret. Stub for tenancy.tests.03's refresh
  rotation cases (oauth-partner-client-secrets.pg.test.ts); mcp.api.01's token route ports it."""
  raise PortStub("function:rotate_mcp_refresh_token")


async def rotate_mcp_refresh_token_for_client(
  session: AsyncSession,
  presented_hash: str,
  new_refresh_hash: str,
  new_key_hash: str,
  new_key_prefix: str,
  grace_seconds: int,
  client_id: str | None,
  client_secret_hash: str | None,
) -> RefreshRotation:
  """The `rotate_mcp_refresh_token_for_client(...)` RPC (db_objects: mcp, python_service): rotates an MCP OAuth
  refresh token with reuse detection, and for a confidential client (api.companies.oauth_partner_secrets) only when
  the request authenticates as the grant's client ('client_auth_required' otherwise, writing nothing). Stub for
  tenancy.tests.03; mcp.api.01's token route ports it."""
  raise PortStub("function:rotate_mcp_refresh_token_for_client")


__all__: Any = [
  "apply_grant_door",
  "execute_gnubok_tool",
  "RefreshRotation",
  "rotate_mcp_refresh_token",
  "rotate_mcp_refresh_token_for_client",
  "bank_connector_mode",
  "get_authorization_header",
  "is_connector_state",
  "sign_connector_state",
  "verify_connector_state",
]
