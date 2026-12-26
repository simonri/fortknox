"""Closing's reads of company_settings, apart from the module's writes: only the settings writer writes that table
(tests/tenancy/test_settings_writer.py)."""

from typing import NamedTuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.tenancy import CompanySettings


async def settings_entity_type(session: AsyncSession, company_id: UUID) -> str | None:
  """company_settings.entity_type, None when it cannot be read."""
  try:
    async with session.begin_nested():
      return (await session.execute(select(CompanySettings.entity_type).where(CompanySettings.company_id == company_id))).scalar_one_or_none()
  except SQLAlchemyError:
    return None


class ReadinessSettings(NamedTuple):
  entity_type: str | None
  accounting_method: str | None


async def readiness_settings(session: AsyncSession, company_id: UUID) -> ReadinessSettings | None:
  """The settings that pick the readiness report's checks, None without a settings row."""
  row = (
    await session.execute(select(CompanySettings.entity_type, CompanySettings.accounting_method).where(CompanySettings.company_id == company_id))
  ).one_or_none()
  return ReadinessSettings(row.entity_type, row.accounting_method) if row else None
