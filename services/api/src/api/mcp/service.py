"""Stubs for the hosted-connector helpers (src/lib/connect/*, owned by mcp) that other modules call before mcp lands
(PLAN 4.10). Each raises PortStub until the mcp executor ports it. The dataclasses are owner values (RULINGS 1): the
shapes the hosted connector routes receive."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import Response

from api.common.port_stub import PortStub
from api.settings import settings


def bank_connector_mode(company_id: str | None = None) -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts bankConnectorMode: `{baseUrl, key}` of the hosted Accounted Connect bank
  proxy when this instance has no Enable Banking credentials of its own (or the company is a canary), else None."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:bankConnectorMode")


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


# --- src/lib/connect/hosted/keys.ts ---


@dataclass
class ValidatedConnectorKey:
  """src/lib/connect/hosted/keys.ts ValidatedConnectorKey; `limits` is ConnectorKeyLimits
  (bank_connections_per_company, skv_connections_per_company, peppol_connections_per_company, sync_min_interval_s)."""

  id: str
  org_number: str
  instance_url: str | None
  scopes: list[str]
  status: str
  current_period_end: str | None
  limits: dict[str, int] = field(default_factory=dict)


# --- src/lib/connect/hosted/with-connector-auth.ts ---


@dataclass
class ConnectorContext:
  """src/lib/connect/hosted/with-connector-auth.ts ConnectorContext (`session` is the TS's service-role client)."""

  request_id: str
  log: Any
  session: AsyncSession | None
  key: ValidatedConnectorKey


type ConnectorHandler = Callable[[Request, ConnectorContext], Awaitable[Response]]


def with_connector_auth(operation: str, handler: ConnectorHandler, *, service: str | None = None) -> Callable[[Request], Awaitable[Response]]:
  """src/lib/connect/hosted/with-connector-auth.ts withConnectorAuth: validates the `gnubok_ck_` connector key
  (Bearer or X-Connector-Key; 401/403/429), runs `handler` with a service session and the key (a raise becomes 500
  INTERNAL_ERROR), sets X-Request-Id and records one connector_usage_events row."""
  raise PortStub("src/lib/connect/hosted/with-connector-auth.ts:withConnectorAuth")


# --- src/lib/connect/hosted/upstream-budget.ts ---


class BudgetResult(TypedDict, total=False):
  ok: bool
  scope: Literal["minute", "hour"]
  retryAfterSec: int


async def reserve_upstream(session: AsyncSession | None, service: Literal["bank", "skatteverket"]) -> BudgetResult:
  """src/lib/connect/hosted/upstream-budget.ts reserveUpstream: `{ok: True}`, or `{ok: False, scope, retryAfterSec}`
  once the global per-minute/per-hour upstream budget is spent."""
  raise PortStub("src/lib/connect/hosted/upstream-budget.ts:reserveUpstream")


# --- src/lib/connect/hosted/ledger.ts (connector_connections) ---

type ConnectorService = Literal["bank", "skatteverket", "peppol"]


async def count_held_connections(session: AsyncSession | None, key_id: str, service: ConnectorService, company_ref: str) -> int:
  """ledger.ts countHeldConnections: active rows plus pending rows younger than the 15-minute consent window."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:countHeldConnections")


async def delete_pending_connection_by_id(session: AsyncSession | None, connection_id: str) -> None:
  raise PortStub("src/lib/connect/hosted/ledger.ts:deletePendingConnectionById")


async def create_pending_connection(session: AsyncSession | None, params: dict[str, Any]) -> str:
  """ledger.ts createPendingConnection: params `{keyId, service, companyRef, provider, pendingState}`; the new id."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:createPendingConnection")


async def find_pending_by_state(session: AsyncSession | None, params: dict[str, Any]) -> dict[str, Any] | None:
  """ledger.ts findPendingByState: params `{keyId, pendingState}`."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:findPendingByState")


async def activate_by_pending_state(session: AsyncSession | None, params: dict[str, Any]) -> dict[str, Any] | None:
  """ledger.ts activateByPendingState: params `{keyId, pendingState, handle, accountUids}`; None when the pending row
  was already consumed."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:activateByPendingState")


async def find_by_handle(session: AsyncSession | None, params: dict[str, Any]) -> dict[str, Any] | None:
  """ledger.ts findByHandle: params `{keyId, service, handle}`."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:findByHandle")


async def find_by_account_uid(session: AsyncSession | None, params: dict[str, Any]) -> dict[str, Any] | None:
  """ledger.ts findByAccountUid: params `{keyId, accountUid}`."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:findByAccountUid")


async def touch_connection(session: AsyncSession | None, connection_id: str) -> None:
  raise PortStub("src/lib/connect/hosted/ledger.ts:touchConnection")


async def revoke_by_handle(session: AsyncSession | None, params: dict[str, Any]) -> None:
  """ledger.ts revokeByHandle: params `{keyId, service, handle}`."""
  raise PortStub("src/lib/connect/hosted/ledger.ts:revokeByHandle")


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
  "BudgetResult",
  "ConnectorContext",
  "ValidatedConnectorKey",
  "activate_by_pending_state",
  "bank_connector_mode",
  "count_held_connections",
  "create_pending_connection",
  "delete_pending_connection_by_id",
  "find_by_account_uid",
  "find_by_handle",
  "find_pending_by_state",
  "get_authorization_header",
  "is_connector_state",
  "reserve_upstream",
  "revoke_by_handle",
  "sign_connector_state",
  "touch_connection",
  "verify_connector_state",
  "with_connector_auth",
]
