"""Database access for the Skatteverket routes."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from api.models.salary import AgiDeclaration
from api.models.tenancy import Company, CompanySettings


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

  async def _row_or_none(self, statement: Select[Any]) -> dict[str, Any] | None:
    """A read whose error the TS never looked at (`const { data } = await ...`): a failed one reads as no row."""
    try:
      async with self.session.begin_nested():
        row = (await self.session.execute(statement)).mappings().one_or_none()
    except SQLAlchemyError:
      return None
    return dict(row) if row is not None else None

  async def agi_declaration(self, period_year: int, period_month: int, *columns: InstrumentedAttribute[Any]) -> dict[str, Any] | None:
    return await self._row_or_none(
      select(*columns).where(
        AgiDeclaration.company_id == self.company_id, AgiDeclaration.period_year == period_year, AgiDeclaration.period_month == period_month
      )
    )

  async def company(self) -> dict[str, Any] | None:
    return await self._row_or_none(select(Company.name, Company.org_number, Company.entity_type).where(Company.id == self.company_id))

  async def bankgiro(self) -> str | None:
    row = await self._row_or_none(select(CompanySettings.bankgiro).where(CompanySettings.company_id == self.company_id))
    return row["bankgiro"] if row else None

  def _due_day_settings(self) -> Select[Any]:
    columns = (CompanySettings.vat_registered, CompanySettings.vat_taxable_base_over_40m)
    return select(*columns).where(CompanySettings.company_id == self.company_id)

  async def due_day_settings(self) -> dict[str, Any]:
    """What decides an AGI's due day. A failed read raises: read as "a small company" it would date a 40 MSEK company's payment wrong."""
    row = (await self.session.execute(self._due_day_settings())).mappings().one_or_none()
    return _due_day_inputs(dict(row) if row is not None else None)

  async def due_day_settings_or_default(self) -> dict[str, Any]:
    return _due_day_inputs(await self._row_or_none(self._due_day_settings()))

  async def stamp_payment_file(self, agi_id: UUID, generated_at: datetime, file_format: str) -> None:
    await self.session.execute(
      update(AgiDeclaration)
      .where(AgiDeclaration.id == agi_id, AgiDeclaration.company_id == self.company_id)
      .values(tax_payment_file_generated_at=generated_at, tax_payment_file_format=file_format)
    )


def _due_day_inputs(row: dict[str, Any] | None) -> dict[str, Any]:
  settings = row or {}
  return {"vat_registered": settings.get("vat_registered") is True, "vat_taxable_base_over_40m": settings.get("vat_taxable_base_over_40m") is True}
