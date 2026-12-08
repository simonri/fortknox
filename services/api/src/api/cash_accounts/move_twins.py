"""The ledger move's plug-in point for the bank rows' twins (src/lib/cash-accounts/move-twins.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.ledger_move_twins implements it before
banking.api.13 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class LedgerMoveTwins:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  prepare: Callable[..., Awaitable[Any]]
  """prepare(session, company_id, moving_cash_account_id, target_cash_account_ids) -> the plan."""
  apply: Callable[..., Awaitable[int]]
  """apply(session, company_id, plan, record) -> how many twins were set aside."""
