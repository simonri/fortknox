"""What the annual report reads of companies and company_settings: read only (company_settings is written through
api.companies)."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.models.tenancy import Company, CompanySettings


@dataclass(frozen=True)
class CompanyFacts:
  """What the report states about the company."""

  name: str
  org_number: str
  # 'unknown' when no form is set, never a guess: the notes must not claim a framework the company is not on.
  entity_type: str
  registered_office: str | None
  aktiekapital: Decimal | None
  antal_aktier: int | None


async def company_facts(session: AsyncSession, company_id: UUID) -> CompanyFacts:
  settings = await session.scalar(select(CompanySettings).where(CompanySettings.company_id == company_id))
  # companies holds the entity type; the one on company_settings is a legacy mirror.
  entity_type = await session.scalar(select(Company.entity_type).where(Company.id == company_id)) or (settings.entity_type if settings else None)
  name = settings.company_name if settings else None
  return CompanyFacts(
    name="Bolaget" if name is None else name,
    org_number=(settings.org_number if settings else None) or "",
    entity_type=entity_type.value if entity_type else "unknown",
    # Säte is its own column, never the postal town (city): the two differ whenever the post goes to another town.
    registered_office=js_trim((settings.registered_office if settings else None) or "") or None,
    aktiekapital=settings.aktiekapital if settings else None,
    antal_aktier=settings.antal_aktier if settings else None,
  )
