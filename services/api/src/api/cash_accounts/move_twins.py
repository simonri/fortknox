"""What a bank ledger move asks of the bank rows (port of src/lib/cash-accounts/move-twins.ts, crm#1701).

A move can put a connected account's feed rows and a statement-file account's rows of the same bank account on one account,
and no import ever compared the two, so every movement would read twice. Before the save, while the accounts are still
apart, `prepare` plans the copies between the moving account and the accounts on the ledger account it moves to; after the
save, `apply` sets aside those that now sit on one account with their twin.

The answer lives with the bank rows (api.transactions.channel_twins) and is plugged in through
api.common.composition.ledger_move_twins, so the ledger never imports the transactions block.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession


class PlannedTwin(TypedDict):
  transaction_id: str
  twin_transaction_id: str


class LedgerMoveTwinsPlan(TypedDict):
  set_aside: Sequence[PlannedTwin]
  over_booked_buckets: int


class LedgerMoveTwinsRecord(TypedDict):
  actor_user_id: str
  correlation_id: str


@dataclass(frozen=True, slots=True)
class LedgerMoveTwins:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  prepare: Callable[[AsyncSession, Any, str, Sequence[str]], Awaitable[LedgerMoveTwinsPlan]]
  """prepare(session, company_id, moving_cash_account_id, target_cash_account_ids): read only, the copies between the
  moving account and the target accounts."""
  apply: Callable[[AsyncSession, Any, LedgerMoveTwinsPlan, LedgerMoveTwinsRecord], Awaitable[int]]
  """apply(session, company_id, plan, record): sets aside the planned copies now on one account; answers how many."""
