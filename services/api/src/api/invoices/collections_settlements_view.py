"""The payouts page's reads and a person's account choices (src/lib/collections/settlements-view.ts, invoicing.api.19).

Stubs (PLAN 4.10), needed by the payout routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_settlements_overview(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """loadSettlementsOverview: the payouts, the collected payments and the connection behind the page."""
  raise PortStub("src/lib/collections/settlements-view.ts:loadSettlementsOverview")


async def load_settlement_detail(session: AsyncSession, company_id: Any, settlement_id: str) -> dict[str, Any] | None:
  """loadSettlementDetail: one payout with its lines, or None when the company has no such payout."""
  raise PortStub("src/lib/collections/settlements-view.ts:loadSettlementDetail")


async def choose_settlement_line_accounts(
  session: AsyncSession, company_id: Any, settlement_id: str, user_id: Any, choices: list[dict[str, Any]]
) -> dict[str, Any]:
  """chooseSettlementLineAccounts: save the person's accounts ({position, accountNumber?, vatAccountNumber?}) on the lines
  the ledger could not place; `{ok: True}` or `{ok: False, code}`."""
  raise PortStub("src/lib/collections/settlements-view.ts:chooseSettlementLineAccounts")
