"""Closing's reads of company_settings, apart from the module's writes: only the settings writer writes that table
(tests/tenancy/test_settings_writer.py)."""

from typing import NamedTuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.models.tenancy import CompanySettings


async def read_settings_entity_type(session: AsyncSession, company_id: UUID) -> str | None:
  """company_settings.entity_type, None without a settings row. Raises RuntimeError when the read fails."""
  try:
    async with session.begin_nested():
      return (await session.execute(select(CompanySettings.entity_type).where(CompanySettings.company_id == company_id))).scalar_one_or_none()
  except DBAPIError as error:
    raise RuntimeError(f"Failed to load company entity type: {pg_error_message(error)}") from error


async def settings_entity_type(session: AsyncSession, company_id: UUID) -> str | None:
  """company_settings.entity_type, None when it cannot be read."""
  try:
    return await read_settings_entity_type(session, company_id)
  except RuntimeError:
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


class StatementCompany(NamedTuple):
  company_name: str | None
  org_number: str | None
  entity_type: str | None


async def statement_company(session: AsyncSession, company_id: UUID) -> StatementCompany | None:
  """Who the förenklat årsbokslut is for, None without a settings row."""
  row = (
    await session.execute(
      select(CompanySettings.company_name, CompanySettings.org_number, CompanySettings.entity_type).where(CompanySettings.company_id == company_id)
    )
  ).one_or_none()
  return StatementCompany(row.company_name, row.org_number, row.entity_type) if row else None


async def bookkeeping_locked_through(session: AsyncSession, company_id: UUID) -> str | None:
  """The company-wide lock date, None without one."""
  locked = (await session.execute(select(CompanySettings.bookkeeping_locked_through).where(CompanySettings.company_id == company_id))).scalar_one_or_none()
  return locked.isoformat() if locked else None


async def finance_lease_capitalisation(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the company capitalises finansiella leasingavtal (K3 20.5); False without a settings row."""
  return bool(await session.scalar(select(CompanySettings.finance_lease_capitalisation).where(CompanySettings.company_id == company_id)))
