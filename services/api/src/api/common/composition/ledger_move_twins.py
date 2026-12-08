"""The bank rows' answer to a ledger move (port of src/lib/composition/ledger-move-twins.ts; contract
api.cash_accounts.move_twins). One answer, the transactions block's (api.transactions.channel_twins)."""

from typing import Any

from api.cash_accounts.move_twins import LedgerMoveTwins
from api.transactions import channel_twins


async def _apply(session: Any, company_id: Any, plan: Any, record: Any) -> int:
  done = await channel_twins.apply_twins(
    session,
    company_id,
    {"set_aside": [*plan["set_aside"]], "over_booked_buckets": plan["over_booked_buckets"]},
    {"actor": {"type": "user", "id": record["actor_user_id"]}, "correlation_id": record["correlation_id"], "reason": "ledger_move"},
  )
  return len(done)


LEDGER_MOVE_TWINS = LedgerMoveTwins(
  module="transactions",
  prepare=lambda session, company_id, moving_cash_account_id, target_cash_account_ids: channel_twins.prepare_move_twins(
    session, company_id, moving_cash_account_id, target_cash_account_ids
  ),
  apply=_apply,
)
