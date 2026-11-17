"""Ledger account services: the entry points other modules import (PLAN 4.10).

get_bas_reference is the port (api.accounts.bas_reference, ledger.api.01). resolve_sek_amount_or_null is
api.currency.currency_utils's port (ledger.api.08), re-exported under the name the bookkeeping engine's stub used
(it calls it as `currency.resolve_sek_amount_or_null` through this module), with resolve_sek_amount and
build_currency_metadata for bookkeeping's accruals and transaction entry lines. find_unresolvable_accounts is
api.accounts.account_validation's port. seed_chart_of_accounts is the port of the
`seed_chart_of_accounts` database function (db_objects python_service), api.accounts.chart_seed (ledger module gate).
"""

from collections.abc import Sequence
from typing import Any

from api.accounts.bas_reference import get_bas_reference
from api.accounts.chart_seed import seed_chart_of_accounts
from api.currency.currency_utils import build_currency_metadata, resolve_sek_amount, resolve_sek_amount_or_null

__all__ = [
  "build_currency_metadata",
  "find_unresolvable_accounts",
  "get_bas_reference",
  "resolve_sek_amount",
  "resolve_sek_amount_or_null",
  "seed_chart_of_accounts",
]


async def find_unresolvable_accounts(session: Any, company_id: Any, account_numbers: Sequence[str]) -> list[str]:
  """src/lib/bookkeeping/account-validation.ts findUnresolvableAccounts (api.accounts.account_validation): the account
  numbers the engine cannot resolve even after its BAS backfill, deduplicated, in first-seen order. Imported at call
  time, as the engine reaches this module while it loads."""
  from api.accounts.account_validation import find_unresolvable_accounts as port

  return await port(session, company_id, account_numbers)
