"""Port of src/lib/collections/service-deps.ts (early, for invoicing.api.16): what the case services (open-case.ts,
case-actions.ts) run with, and the one shape their refusals take.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_adapters import collections_adapter_for
from api.invoices.collections_errors import COLLECTIONS_ERROR_MESSAGES, COLLECTIONS_UNAVAILABLE, CollectionsError
from api.invoices.collections_flags import CollectionsEnv, CollectionsGateFacts, CollectionsPath, collections_gate
from api.invoices.collections_port import CollectionsAdapter, CollectionsCallContext, CollectionsRoute
from api.invoices.collections_rows import Row, read_row
from api.logging import Logger

type AdapterFor = Callable[[CollectionsRoute], CollectionsAdapter | None]


@dataclass(frozen=True, slots=True)
class CollectionsActor:
  user_id: str
  name: str


@dataclass(frozen=True, slots=True)
class CollectionsServiceDeps:
  session: AsyncSession
  company_id: str
  actor: CollectionsActor
  # 'web' = a person in the dashboard; 'agent' = MCP or the v1 API (no attestations, web-only approvals refused).
  channel: Literal["web", "agent"]
  # The company's gate facts, read by the caller.
  facts: CollectionsGateFacts
  env: CollectionsEnv
  now: Callable[[], datetime] | None = None
  adapter_for: AdapterFor | None = None
  log: Logger | None = None


type CollectionsRefusal = dict[str, Any]
"""A refusal the service answers instead of acting: {ok: False, code (a structured-error registry code), status, details?,
upstream? (the provider's CollectionsError, worded with the provider's name)}."""

_REFUSAL_STATUS = {
  "COLLECTION_CASE_NOT_FOUND": 404,
  "INVOICE_NOT_FOUND": 404,
  "COLLECTION_ATTESTATION_WEB_ONLY": 403,
  "COLLECTION_ACTION_MESSAGE_REQUIRED": 400,
  "COLLECTION_PAUSE_UNTIL_INVALID": 400,
  "COLLECTION_DOCUMENT_TOO_LARGE": 413,
  "COLLECTIONS_CONNECTION_NOT_FOUND": 409,
  "COLLECTIONS_UNAVAILABLE": 503,
}


def refusal(code: str, details: Mapping[str, Any] | None = None) -> CollectionsRefusal:
  answer: CollectionsRefusal = {"ok": False, "code": code, "status": _REFUSAL_STATUS.get(code, 409)}
  return {**answer, "details": dict(details)} if details is not None else answer


def gate_refusal(path: CollectionsPath, facts: CollectionsGateFacts, env: CollectionsEnv) -> CollectionsRefusal | None:
  """The refusal for a gate decision that said no. CAPABILITY_REQUIRED is answered with the paywall envelope by the doors."""
  decision = collections_gate(path, facts, env)
  return None if decision["allowed"] else {"ok": False, "code": decision["code"], "status": decision["status"]}


def service_log(log: Logger | None, scope: str) -> Logger:
  return log or structlog.get_logger(scope)


async def load_connection_by_id(session: AsyncSession, company_id: Any, connection_id: str) -> Row | None:
  return await read_row(
    session,
    "SELECT * FROM collection_connections WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)",
    c=str(company_id),
    i=connection_id,
  )


async def land(session: AsyncSession) -> None:
  """Commit what a case service has written so far, as each of Accounted's writes was a request of its own. The provider acts on a
  claim the moment it is called, so what the ledger knows about it must outlive a failure later in the same request."""
  await session.commit()


def adapter_for_connection(adapter_for: AdapterFor | None, connection: Mapping[str, Any]) -> CollectionsAdapter:
  """The adapter for a connection's route; COLLECTIONS_UNAVAILABLE when this installation has none for it."""
  adapter = (adapter_for or collections_adapter_for)(connection["route"])
  if adapter is None:
    raise CollectionsError("No collections adapter for this connection route on this installation", code=COLLECTIONS_UNAVAILABLE, retryable=False)
  return adapter


def call_context(company_id: Any, connection: Mapping[str, Any]) -> CollectionsCallContext:
  return CollectionsCallContext(company_id=str(company_id), connection_handle=connection["connection_handle"])


def has_collections_wording(code: str) -> bool:
  """Whether a door can fill in the provider's name for a code."""
  return code in COLLECTIONS_ERROR_MESSAGES
