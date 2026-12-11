"""The ledger analysis behind the agent's context and "Vad din agent vet": the get_ledger_usage_stats and
get_ledger_deep_context RPCs (db_objects: reports, python_service; called by src/lib/agent-context/ledger-context.ts
and src/lib/agent-context/ledger-deep.ts).

Stubs (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_card_account_kind.py); agent.api.02 ports
them with src/lib/agent-context.
"""

from datetime import date
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def get_ledger_usage_stats(session: Any, company_id: UUID, from_date: date) -> dict[str, Any]:
  """The company's posted-ledger usage since `from_date` as the RPC's jsonb: account usage, counterparty_patterns
  (counterparty, dominant_account_number, ...) and the rest. A counterparty's dominant account leaves out the
  settlement ledgers of the company's cash accounts, card ledgers included (migration 20261028090000)."""
  raise PortStub("function:get_ledger_usage_stats")


async def get_ledger_deep_context(session: Any, company_id: UUID, from_date: date | None = None) -> dict[str, Any]:
  """The entity-resolved ledger analysis as the RPC's jsonb: counterparty_entities (name, dominant_account_number,
  dominant_account_total, total_amount in SEK, ...) and the rest; a card ledger is never a counterparty's dominant
  account."""
  raise PortStub("function:get_ledger_deep_context")
