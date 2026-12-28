"""Port of src/lib/invoices/distribution/port.ts and registry.ts: sending an invoice the ledger issued, as its own PDF, by post,
to a digital mailbox or as an e-invoice in the debtor's internet bank, through the provider the company activated for collections.

The contract family and Connect's paths are named `delivery`; inside the ledger the user-facing act and the invoice_deliveries
channel are named `distribution` ("Utskick"), because a channel `delivery` inside a table called invoice_deliveries would say
nothing.

Same shape as the collections port (collections_port): the contract's mappings in and out, one Connect adapter and one
deterministic fake, failures raised as CollectionsError, and gating decided by the caller (collections_flags; send and the
methods lookup are start paths). The adapter that serves a company is the one whose route equals its collections connection row
(delivery shares the connection and the paid capability with collections): explicit registration, no fallback from 'connect' to
the fake.
"""

from typing import Protocol

from api.invoices.collections_port import Answer, CollectionsCallContext, CollectionsRoute, Input


class DeliveryAdapter(Protocol):
  @property
  def route(self) -> CollectionsRoute: ...

  async def methods(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    """Whether a debtor is reachable by Kivra or e-invoice. Called only on an explicit pick of one of them."""
    ...

  async def send(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def status(self, ctx: CollectionsCallContext, request: Input) -> list[Answer]: ...


_adapters: dict[CollectionsRoute, DeliveryAdapter] = {}


def register_delivery_adapter(adapter: DeliveryAdapter) -> None:
  _adapters[adapter.route] = adapter


def resolve_delivery_adapter(route: CollectionsRoute) -> DeliveryAdapter | None:
  """The adapter for a connection row's route, or None when it has none on this installation."""
  return _adapters.get(route)


def reset_delivery_adapters_for_tests() -> None:
  _adapters.clear()
