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


def bank_connector_mode(company_id: str | None = None) -> dict[str, str] | None:
  """src/lib/connect/instance/upstreams.ts bankConnectorMode: `{baseUrl, key}` of the hosted Accounted Connect bank
  proxy when this instance has no Enable Banking credentials of its own (or the company is a canary), else None."""
  raise PortStub("src/lib/connect/instance/upstreams.ts:bankConnectorMode")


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


__all__: Any = [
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
