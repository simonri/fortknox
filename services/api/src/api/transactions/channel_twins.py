"""A bank row's twins on another channel of the same account (src/lib/transactions/channel-twins.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.ledger_move_twins); banking.api.18 ports them.
"""

from typing import Any

from api.common.port_stub import PortStub


async def prepare_move_twins(session: Any, company_id: Any, moving_cash_account_id: str, target_cash_account_ids: Any) -> Any:
  raise PortStub("src/lib/transactions/channel-twins.ts:prepareMoveTwins")


async def apply_twins(session: Any, company_id: Any, plan: Any, record: Any) -> list[Any]:
  raise PortStub("src/lib/transactions/channel-twins.ts:applyTwins")
