"""Asset register services. Stubs for the parts other modules need before assets is ported (PLAN 4.10)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def commit_asset_depreciation(
  session: AsyncSession,
  company_id: UUID | str,
  asset_id: str,
  entry_id: str,
  fiscal_period_id: str,
  planned_depreciation: Decimal | float | int,
  expected_opening_amount: Decimal | float | int,
  expected_opening_date: str | None,
) -> list[dict[str, Any]]:
  """The `commit_asset_depreciation(p_company_id, p_asset_id, p_entry_id, p_fiscal_period_id, p_planned_depreciation,
  p_expected_opening_amount, p_expected_opening_date, p_actor_type, p_actor_label)` RPC (db_objects: assets,
  python_service): under the asset row lock, commit the depreciation draft through commit_journal_entry and write its
  depreciation_schedules link, in one transaction. The actor is the run_with_actor() scope
  (api.bookkeeping.actor_context). Returns the RPC's rows [{voucher_number, schedule_id}]. Only
  api.bookkeeping.engine.create_asset_depreciation_entry calls it (PLAN 4.3). A refusal raises
  api.bookkeeping.journal_rpc.RpcError with the SQL's message and SQLSTATE: 23505 the (asset, period) is already posted,
  P0002 the asset is gone, PT409 'ASSET_OPENING_CHANGED', 22023 a bad draft."""
  raise PortStub("function:commit_asset_depreciation")
