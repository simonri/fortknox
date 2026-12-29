"""Reads and writes of `company_formations`, always filtered by the owning user (the table had no write policies: every
statement ran on the service role, scoped to the user's own id), and the two writes setup makes on the new company's own rows."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.corporate import CompanyFormation, CompanyFormationStatus
from api.models.tax import Deadline, DeadlineStatus
from api.models.tenancy import Company


async def get(session: AsyncSession, user_id: UUID, formation_id: UUID) -> CompanyFormation | None:
  result = await session.execute(select(CompanyFormation).where(CompanyFormation.user_id == user_id, CompanyFormation.id == formation_id))
  return result.scalar_one_or_none()


async def current(session: AsyncSession, user_id: UUID) -> CompanyFormation | None:
  """The user's current formation: the newest one that is not cancelled."""
  result = await session.execute(
    select(CompanyFormation)
    .where(CompanyFormation.user_id == user_id, CompanyFormation.status != CompanyFormationStatus.CANCELLED)
    .order_by(CompanyFormation.created_at.desc())
    .limit(1)
  )
  return result.scalar_one_or_none()


async def add(session: AsyncSession, formation: CompanyFormation) -> CompanyFormation:
  session.add(formation)
  await session.flush()
  await session.refresh(formation)
  return formation


async def open_registers(session: AsyncSession, company_id: UUID) -> None:
  """The Bolaget registers open for this company (api.corporate.gate)."""
  await session.execute(update(Company).where(Company.id == company_id).values(bolaget_registers_enabled=True))


async def submit_deadline(session: AsyncSession, company_id: UUID, source_key: str, completed_at: datetime) -> None:
  await session.execute(
    update(Deadline)
    .where(Deadline.company_id == company_id, Deadline.source_key == source_key)
    .values(is_completed=True, completed_at=completed_at, status=DeadlineStatus.SUBMITTED, status_changed_at=datetime.now(UTC))
  )
