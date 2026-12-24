"""The collections sync run (src/lib/collections/sync.ts, invoicing.api.20).

Stub (PLAN 4.10), needed by the invoices.collections_sync job (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from api.common.port_stub import PortStub


async def run_collections_sync(*, started_at_ms: int) -> dict[str, Any]:
  """runCollectionsSync: poll pending activations, drain the forwards, refresh the cases and book what the provider
  collected and paid out; answers its counts. Opens its own sessions, one per company."""
  raise PortStub("src/lib/collections/sync.ts:runCollectionsSync")
