"""Port of src/lib/invoices/distribution/adapters/connector.ts: the delivery adapter that talks to Accounted Connect
(`/api/connect/delivery/*`), with the same headers, validation and error mapping as the collections Connect adapter.

Connect gives `send` 120 s (it registers, uploads and dispatches, each step resumable), so the ledger waits 130 s for it and 30 s
for the rest. A timeout leaves the delivery row reserved and is retried with the same key.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import Answer, CollectionsCallContext, CollectionsRoute, Input
from api.mcp import service as connect
from api.mcp.connect_delivery_contract import DELIVERY_OPERATIONS, DeliveryOperation

DELIVERY_SEND_TIMEOUT_MS = 130_000
DELIVERY_DEFAULT_TIMEOUT_MS = 30_000


def delivery_timeout_ms(operation: DeliveryOperation) -> int:
  return DELIVERY_SEND_TIMEOUT_MS if operation == "send" else DELIVERY_DEFAULT_TIMEOUT_MS


@dataclass(frozen=True, slots=True)
class ConnectorDeliveryAdapterDeps:
  fetch: Any = None
  timeout_ms: Callable[[DeliveryOperation], float] = delivery_timeout_ms


class ConnectorDeliveryAdapter:
  """createConnectorDeliveryAdapter."""

  route: CollectionsRoute = "connect"

  def __init__(self, upstream: Mapping[str, str], deps: ConnectorDeliveryAdapterDeps | None = None) -> None:
    self._upstream = dict(upstream)
    self._deps = deps or ConnectorDeliveryAdapterDeps()

  async def _call(self, operation: DeliveryOperation, ctx: CollectionsCallContext, body: Input) -> Any:
    try:
      return await connect.call_connector_operation(
        upstream=self._upstream,
        operation=f"delivery.{operation}",
        definition=DELIVERY_OPERATIONS[operation],
        body=body,
        company_id=ctx.company_id,
        connection_handle=ctx.connection_handle,
        timeout_ms=self._deps.timeout_ms(operation),
        fetch=self._deps.fetch,
      )
    except connect.ConnectorCallError as error:
      raise CollectionsError.from_connector(error) from error

  async def methods(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("methods", ctx, request)

  async def send(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    return await self._call("send", ctx, request)

  async def status(self, ctx: CollectionsCallContext, request: Input) -> list[Answer]:
    return await self._call("status", ctx, request)
