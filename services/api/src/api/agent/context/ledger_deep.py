"""The entity-resolved counterparties and suppliers behind "Vad din agent vet" (port of src/lib/agent-context/ledger-deep.ts):
name variants merged, the real spend of the booked verifikat, and recurrence, over the full history
(api.agent.ledger_context.get_ledger_deep_context)."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import ledger_context


async def build_deep_entities(session: AsyncSession, company_id: UUID | str, from_date: date | None = None) -> dict[str, list[dict[str, Any]]]:
  """buildDeepEntities: counterparty_entities and supplier_entities, each entity with its `kind`. `from_date` None is all
  history."""
  try:
    async with session.begin_nested():
      found = await ledger_context.get_ledger_deep_context(session, company_id, from_date)
  except SQLAlchemyError as error:
    raise RuntimeError(f"ledger deep context failed: {error}") from error
  return {
    "counterparty_entities": [{**entity, "kind": "counterparty"} for entity in found.get("counterparty_entities") or []],
    "supplier_entities": [{**entity, "kind": "supplier"} for entity in found.get("supplier_entities") or []],
  }
