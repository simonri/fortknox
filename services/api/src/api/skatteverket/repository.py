"""Database access for the Skatteverket routes."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.salary import AgiDeclaration


class TaxPaymentRepository:
  def __init__(self, session: AsyncSession, company_id: UUID) -> None:
    self.session = session
    self.company_id = company_id

  async def agi_declaration_id(self, period_year: int, period_month: int) -> UUID | None:
    return (
      await self.session.execute(
        select(AgiDeclaration.id).where(
          AgiDeclaration.company_id == self.company_id, AgiDeclaration.period_year == period_year, AgiDeclaration.period_month == period_month
        )
      )
    ).scalar_one_or_none()

  async def mark_paid(self, agi_id: UUID, paid_at: datetime) -> None:
    await self.session.execute(
      update(AgiDeclaration).where(AgiDeclaration.company_id == self.company_id, AgiDeclaration.id == agi_id).values(tax_paid_at=paid_at)
    )
