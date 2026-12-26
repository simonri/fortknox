"""Queries of the year-end stock counts (inventory_counts, inventory_count_rows) and of what they point at."""

from collections.abc import Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.rows import column_values
from api.models.corporate import SigningRequest, SigningRequestSigner
from api.models.parties import Article
from api.models.platform import InventoryCount, InventoryCountRow

_RECORD = (
  "id",
  "company_id",
  "fiscal_period_id",
  "balance_date",
  "count_date",
  "roll_forward_note",
  "note",
  "status",
  "signer_name",
  "signed_at",
  "signed_document_id",
  "signing_request_id",
  "journal_entry_id",
  "booked_at",
  "created_at",
  "updated_at",
)
_RECORD_COLUMNS = [getattr(InventoryCount, name) for name in _RECORD]
_ROW = ("id", "position", "article_id", "description", "category", "unit", "quantity", "unit_cost", "write_down_percent", "value")
_ROW_COLUMNS = [getattr(InventoryCountRow, name) for name in _ROW]
_LISTED = 200


async def count(session: AsyncSession, company_id: UUID, count_id: UUID) -> dict[str, Any] | None:
  statement = select(*_RECORD_COLUMNS).where(InventoryCount.company_id == company_id, InventoryCount.id == count_id)
  row = (await session.execute(statement)).one_or_none()
  return column_values(row, _RECORD) if row else None


async def counts(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID | None) -> list[dict[str, Any]]:
  """The latest counts, newest first, optionally of one fiscal year."""
  statement = select(*_RECORD_COLUMNS).where(InventoryCount.company_id == company_id).order_by(InventoryCount.created_at.desc()).limit(_LISTED)
  if fiscal_period_id is not None:
    statement = statement.where(InventoryCount.fiscal_period_id == fiscal_period_id)
  return [column_values(row, _RECORD) for row in await session.execute(statement)]


async def lock_year(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, str]:
  """The status of each of the fiscal year's counts by id, held against another booking until the transaction ends."""
  statement = select(InventoryCount.id, InventoryCount.status).where(
    InventoryCount.company_id == company_id, InventoryCount.fiscal_period_id == fiscal_period_id
  )
  return {str(row.id): row.status for row in await session.execute(statement.order_by(InventoryCount.id).with_for_update())}


async def count_rows(session: AsyncSession, company_id: UUID, count_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_ROW_COLUMNS).where(InventoryCountRow.company_id == company_id, InventoryCountRow.inventory_count_id == count_id)
  return [column_values(row, _ROW) for row in await session.execute(statement.order_by(InventoryCountRow.position))]


async def row_totals(session: AsyncSession, company_id: UUID, count_ids: Sequence[str]) -> dict[str, tuple[int, Decimal]]:
  """How many rows each count has and their value together, for the counts that have any."""
  statement = (
    select(InventoryCountRow.inventory_count_id, func.count(), func.sum(InventoryCountRow.value))
    .where(InventoryCountRow.company_id == company_id, InventoryCountRow.inventory_count_id.in_([UUID(id_) for id_ in count_ids]))
    .group_by(InventoryCountRow.inventory_count_id)
  )
  return {str(count_id): (rows, value) for count_id, rows, value in await session.execute(statement)}


async def known_articles(session: AsyncSession, company_id: UUID, article_ids: Collection[str]) -> set[str]:
  statement = select(Article.id).where(Article.company_id == company_id, Article.id.in_([UUID(id_) for id_ in article_ids]))
  return {str(id_) for id_ in await session.scalars(statement)}


async def insert_count(session: AsyncSession, company_id: UUID, user_id: UUID, values: Mapping[str, Any]) -> dict[str, Any]:
  statement = insert(InventoryCount).values(company_id=company_id, user_id=user_id, **values).returning(*_RECORD_COLUMNS)
  return column_values((await session.execute(statement)).one(), _RECORD)


async def update_count(session: AsyncSession, company_id: UUID, count_id: UUID, *, status: str, values: Mapping[str, Any]) -> dict[str, Any] | None:
  """The record as changed, None when it no longer has `status`."""
  statement = (
    update(InventoryCount)
    .where(InventoryCount.company_id == company_id, InventoryCount.id == count_id, InventoryCount.status == status)
    .values(**values)
    .returning(*_RECORD_COLUMNS)
    .execution_options(synchronize_session=False)
  )
  row = (await session.execute(statement)).one_or_none()
  return column_values(row, _RECORD) if row else None


async def delete_count(session: AsyncSession, company_id: UUID, count_id: UUID) -> None:
  statement = delete(InventoryCount).where(InventoryCount.company_id == company_id, InventoryCount.id == count_id)
  await session.execute(statement.execution_options(synchronize_session=False))


async def replace_rows(session: AsyncSession, company_id: UUID, count_id: UUID, rows: Sequence[Mapping[str, Any]]) -> None:
  statement = delete(InventoryCountRow).where(InventoryCountRow.company_id == company_id, InventoryCountRow.inventory_count_id == count_id)
  await session.execute(statement.execution_options(synchronize_session=False))
  if rows:
    await session.execute(insert(InventoryCountRow), [{"company_id": company_id, "inventory_count_id": count_id, **row} for row in rows])


async def signing_request(session: AsyncSession, company_id: UUID, request_id: UUID) -> SigningRequest | None:
  statement = select(SigningRequest).where(SigningRequest.company_id == company_id, SigningRequest.id == request_id)
  return (await session.scalars(statement.execution_options(populate_existing=True))).one_or_none()


async def first_signer(session: AsyncSession, company_id: UUID, request_id: UUID) -> SigningRequestSigner | None:
  statement = (
    select(SigningRequestSigner)
    .where(SigningRequestSigner.company_id == company_id, SigningRequestSigner.signing_request_id == request_id)
    .order_by(SigningRequestSigner.position)
    .limit(1)
  )
  return (await session.scalars(statement.execution_options(populate_existing=True))).one_or_none()
