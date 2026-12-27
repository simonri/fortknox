"""Queries of the transition to K3 (k3_transitions). The table's guard (a committed transition keeps its year and relief and is
never deleted) refuses as an RpcError with its SQLSTATE and message, each write rolled back to its own savepoint."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import as_rpc_error
from api.closing.rows import column_values
from api.models.assets import AssetTransitionSplit
from api.models.bookkeeping import FiscalPeriod, JournalEntry
from api.models.platform import K3Transition

_COLUMNS = (
  "id",
  "fiscal_period_id",
  "deferred_tax_relief",
  "relief_rules",
  "changed_principles",
  "journal_entry_id",
  "opening_deferred_tax",
  "deferred_tax_items",
  "committed_at",
)
_PERIOD_COLUMNS = ("id", "name", "period_start", "period_end", "is_closed", "locked_at")


async def k3_transition(session: AsyncSession, company_id: UUID) -> tuple[dict[str, Any], str | None] | None:
  """The company's transition and the status of its voucher (None without one); None when it is not started."""
  row = (
    await session.execute(
      select(*(getattr(K3Transition, name) for name in _COLUMNS), JournalEntry.status.label("entry_status"))
      .outerjoin(JournalEntry, JournalEntry.id == K3Transition.journal_entry_id)
      .where(K3Transition.company_id == company_id)
    )
  ).one_or_none()
  return (column_values(row, _COLUMNS), row.entry_status) if row else None


async def transition_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """{id, name, period_start, period_end, is_closed, locked_at} of a fiscal year."""
  row = (
    await session.execute(
      select(*(getattr(FiscalPeriod, name) for name in _PERIOD_COLUMNS)).where(FiscalPeriod.company_id == company_id, FiscalPeriod.id == UUID(fiscal_period_id))
    )
  ).one_or_none()
  return column_values(row, _PERIOD_COLUMNS) if row else None


async def transition_split_count(session: AsyncSession, company_id: UUID, transition_id: str) -> int:
  """How many assets are split on components at the transition (35.18)."""
  splits = select(func.count()).select_from(AssetTransitionSplit)
  return await session.scalar(splits.where(AssetTransitionSplit.company_id == company_id, AssetTransitionSplit.transition_id == UUID(transition_id))) or 0


@as_rpc_error
async def insert_k3_transition(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> None:
  await session.execute(insert(K3Transition).values(company_id=company_id, fiscal_period_id=UUID(fiscal_period_id), created_by=user_id))


@as_rpc_error
async def update_k3_transition(session: AsyncSession, company_id: UUID, transition_id: str, values: Mapping[str, Any]) -> None:
  await session.execute(update(K3Transition).where(K3Transition.company_id == company_id, K3Transition.id == UUID(transition_id)).values(**values))


@as_rpc_error
async def delete_k3_transition(session: AsyncSession, company_id: UUID, transition_id: str) -> None:
  await session.execute(delete(K3Transition).where(K3Transition.company_id == company_id, K3Transition.id == UUID(transition_id)))
