"""Port of src/lib/collections/adapters/connector.ts: the collections adapter that talks to Accounted Connect
(`/api/connect/collections/*`). It speaks the contract's operations only: Connect owns the provider's API, its ids and its
credentials, and answers with provider-neutral shapes.

Every company call carries X-Connector-Company and, once onboarded, X-Connector-Connection; every call carries
X-Connect-Contract-Version (api.mcp.service.call_connector_operation). Requests are validated against the contract before they
leave; answers are validated on the way in, and a mismatch is a protocol error that is never retried.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import Answer, CollectionsCallContext, CollectionsRoute, Input
from api.mcp import service as connect
from api.mcp.connect_collections_contract import COLLECTIONS_OPERATIONS, CollectionsOperation

# Connect gives the resumable writes (onboard, openCase) 120 s and everything else 30 s, so the ledger waits a little longer
# than Connect for each and hears Connect's own answer, its timeout included, instead of abandoning a call Connect is still
# making. A timeout is never treated as a failure: the caller keeps the row as submitted and retries with the same idempotency
# key, which Connect resumes or replays.
COLLECTIONS_LONG_TIMEOUT_MS = 130_000
COLLECTIONS_DEFAULT_TIMEOUT_MS = 30_000
_LONG_OPERATIONS: frozenset[CollectionsOperation] = frozenset({"onboard", "openCase"})


def collections_timeout_ms(operation: CollectionsOperation) -> int:
  return COLLECTIONS_LONG_TIMEOUT_MS if operation in _LONG_OPERATIONS else COLLECTIONS_DEFAULT_TIMEOUT_MS


@dataclass(frozen=True, slots=True)
class ConnectorCollectionsAdapterDeps:
  fetch: Any = None
  timeout_ms: Callable[[CollectionsOperation], float] = collections_timeout_ms


class ConnectorCollectionsAdapter:
  """createConnectorCollectionsAdapter."""

  route: CollectionsRoute = "connect"

  def __init__(self, upstream: Mapping[str, str], deps: ConnectorCollectionsAdapterDeps | None = None) -> None:
    self._upstream = dict(upstream)
    self._deps = deps or ConnectorCollectionsAdapterDeps()

  async def _call(self, operation: CollectionsOperation, ctx: CollectionsCallContext | None, body: Input) -> Any:
    try:
      return await connect.call_connector_operation(
        upstream=self._upstream,
        operation=f"collections.{operation}",
        definition=COLLECTIONS_OPERATIONS[operation],
        body=body,
        company_id=ctx.company_id if ctx else None,
        connection_handle=ctx.connection_handle if ctx else None,
        timeout_ms=self._deps.timeout_ms(operation),
        fetch=self._deps.fetch,
      )
    except connect.ConnectorCallError as error:
      raise CollectionsError.from_connector(error) from error

  async def connection(self, ctx: CollectionsCallContext) -> Answer:
    return await self._call("connection", ctx, {})

  async def onboard(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("onboard", ctx, request)

  async def cancel_onboarding(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("cancelOnboarding", ctx, request)

  async def accept_terms(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("acceptTerms", ctx, request)

  async def start_signature(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("startSignature", ctx, request)

  async def update_settings(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("updateSettings", ctx, request)

  async def disconnect(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("disconnect", ctx, request)

  async def open_case(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("openCase", ctx, request)

  async def get_case(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("getCase", ctx, request)

  async def case_action(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("caseAction", ctx, request)

  async def case_document(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("caseDocument", ctx, request)

  async def register_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("registerPayment", ctx, request)

  async def revert_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("revertPayment", ctx, request)

  async def register_credit_note(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("registerCreditNote", ctx, request)

  async def changes(self, request: Input) -> Answer:
    return await self._call("changes", None, request)

  async def settlements(self, ctx: CollectionsCallContext, request: Input) -> list[Answer]:
    return await self._call("settlements", ctx, request)

  async def settlement(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("settlement", ctx, request)

  async def settlement_document(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("settlementDocument", ctx, request)

  async def mark_settlement_booked(self, ctx: CollectionsCallContext, request: Input) -> None:
    await self._call("settlementBooked", ctx, request)
