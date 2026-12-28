"""Capital events' queries. Amounts are Decimal; ids and dates are text, as the services compare them."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.models.corporate import ShareholderContribution
from api.models.platform import CapitalChange
from api.models.tenancy import CompanySettings

_CONTRIBUTION = tuple(
  getattr(ShareholderContribution, name)
  for name in (
    "id party_id kind repays_contribution_id promised_on amount conditional decided_on decided_by decision_id document_id counter_account "
    + "journal_entry_id status note created_at"
  ).split()
)
_CHANGE = tuple(
  getattr(CapitalChange, name)
  for name in (
    "id kind decided_on decided_by decision_id document_id share_class_id share_count share_capital_amount price_per_share premium_amount "
    + "subscription_start subscription_end source_account purpose target_account allotments registered_on payment_entry_id registration_entry_id "
    + "status note created_at"
  ).split()
)


def _row(mapping: Any) -> dict[str, Any]:
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


async def contributions(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_CONTRIBUTION).where(ShareholderContribution.company_id == company_id).order_by(ShareholderContribution.promised_on.desc())
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def insert_contribution(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(ShareholderContribution).values(company_id=company_id, **values).returning(ShareholderContribution.id)
  return str((await session.execute(statement)).scalar_one())


async def capital_changes(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_CHANGE).where(CapitalChange.company_id == company_id).order_by(CapitalChange.decided_on.desc())
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def capital_change(session: AsyncSession, company_id: UUID, change_id: str) -> dict[str, Any] | None:
  statement = select(*_CHANGE).where(CapitalChange.company_id == company_id, CapitalChange.id == UUID(change_id))
  row = (await session.execute(statement)).mappings().one_or_none()
  return _row(row) if row is not None else None


async def insert_capital_change(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(CapitalChange).values(company_id=company_id, **values).returning(CapitalChange.id)
  return str((await session.execute(statement)).scalar_one())


async def update_capital_change(session: AsyncSession, company_id: UUID, change_id: str, **values: Any) -> None:
  await session.execute(update(CapitalChange).where(CapitalChange.company_id == company_id, CapitalChange.id == UUID(change_id)).values(**values))


async def share_capital_settings(session: AsyncSession, company_id: UUID) -> tuple[Decimal | None, int | None]:
  """(aktiekapital, antal aktier) of the company settings."""
  statement = select(CompanySettings.aktiekapital, CompanySettings.antal_aktier).where(CompanySettings.company_id == company_id)
  row = (await session.execute(statement)).one_or_none()
  return (row.aktiekapital, row.antal_aktier) if row is not None else (None, None)
