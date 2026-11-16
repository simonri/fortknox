"""Ledger account services: the entry points other modules import (PLAN 4.10).

get_bas_reference is the port (api.accounts.bas_reference, ledger.api.01). resolve_sek_amount_or_null is
api.currency.currency_utils's port (ledger.api.08), re-exported under the name the bookkeeping engine's stub used
(it calls it as `currency.resolve_sek_amount_or_null` through this module). seed_chart_of_accounts is still a stub:
the `seed_chart_of_accounts` database function (db_objects python_service) is not ported yet.
"""

from typing import Any

from api.accounts.bas_reference import get_bas_reference
from api.common.port_stub import PortStub
from api.currency.currency_utils import resolve_sek_amount_or_null

__all__ = ["get_bas_reference", "resolve_sek_amount_or_null", "seed_chart_of_accounts"]


async def seed_chart_of_accounts(session: Any, company_id: Any, entity_type: str) -> None:
  """The `seed_chart_of_accounts(p_company_id, p_entity_type)` function (db_objects: ledger, python_service): seed
  the company's BAS chart of accounts for its legal form."""
  raise PortStub("function:seed_chart_of_accounts")
