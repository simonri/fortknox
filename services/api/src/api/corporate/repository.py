"""Corporate (Bolaget) queries."""

from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.corporate import ShareRegisterEvent


async def has_share_register_events(session: AsyncSession, company_id: UUID) -> bool:
  return bool(await session.scalar(select(exists().where(ShareRegisterEvent.company_id == company_id))))
