"""Ledger account services: the entry points other modules import (PLAN 4.10).

get_bas_reference is the port (api.accounts.bas_reference, ledger.api.01). seed_chart_of_accounts is still a stub:
the per-entity-type seed is ledger.api.08's (src/lib/reference-data/seed.ts with the seed_chart_of_accounts
function).
"""

from typing import Any

from api.accounts.bas_reference import get_bas_reference
from api.common.port_stub import PortStub

__all__ = ["get_bas_reference", "seed_chart_of_accounts"]


async def seed_chart_of_accounts(session: Any, company_id: Any, entity_type: str) -> None:
  """The `seed_chart_of_accounts(p_company_id, p_entity_type)` function (db_objects: ledger, python_service): seed
  the company's BAS chart of accounts for its legal form."""
  raise PortStub("function:seed_chart_of_accounts")
