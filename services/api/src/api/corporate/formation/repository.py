"""Reads and writes of `company_formations`, always filtered by the owning user (the table had no write policies: every
statement ran on the service role, scoped to the user's own id)."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.corporate import CompanyFormation, CompanyFormationStatus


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
