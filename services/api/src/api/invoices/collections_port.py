"""Port of src/lib/collections/port.ts (early, for invoicing.api.15's adapters): reminders, debt collection and the provider's
payouts, in provider-neutral terms.

Provider code lives only in Accounted Connect. Fortknox has one adapter that talks to Connect (collections_adapters.connector)
and a deterministic fake (collections_adapters.fake) for tests, local development and sandbox companies. Which one serves a
company is decided by its connection row (`collection_connections.route`), never by a company-wide setting
(collections_registry).

Inputs and answers are the contract's own camelCase mappings (api.mcp.connect_collections_contract, amounts as Decimal), so
the port and the wire cannot drift. Failures are raised as CollectionsError.

Gating is NOT the adapter's job: the start gates and the obligation paths are decided by every caller (routes, operations,
crons) before an adapter is called.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

type CollectionsRoute = Literal["connect", "fake"]
"""Which implementation an adapter is; equals `collection_connections.route` of the rows it serves."""

type Input = Mapping[str, Any]
type Answer = dict[str, Any]


@dataclass(frozen=True, slots=True)
class CollectionsCallContext:
  """Who a company call is for: the ledger's own company id (X-Connector-Company) and the opaque handle onboarding returned,
  None before (X-Connector-Connection, so Connect checks ownership by hash without storing the provider's id)."""

  company_id: str
  connection_handle: str | None


class CollectionsAdapter(Protocol):
  @property
  def route(self) -> CollectionsRoute: ...

  # The connection (one per company).
  async def connection(self, ctx: CollectionsCallContext) -> Answer: ...
  async def onboard(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def cancel_onboarding(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def accept_terms(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def start_signature(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def update_settings(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def disconnect(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...

  # Cases.
  async def open_case(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def get_case(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def case_action(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def case_document(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...

  # Money the ledger reports to the provider: every direct payment and credit note on a case invoice.
  async def register_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def revert_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def register_credit_note(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...

  # The change feed, key-wide: each change names its company.
  async def changes(self, request: Input) -> Answer: ...

  # Settlements (the provider's payouts).
  async def settlements(self, ctx: CollectionsCallContext, request: Input) -> list[Answer]: ...
  async def settlement(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def settlement_document(self, ctx: CollectionsCallContext, request: Input) -> Answer: ...
  async def mark_settlement_booked(self, ctx: CollectionsCallContext, request: Input) -> None: ...
