"""What the income tax declarations (INK2 and the NE-bilaga) read of the company and its räkenskapsår."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_row


class DeclarationRepository:
  def __init__(self, session: AsyncSession, company_id: UUID | str) -> None:
    self.session = session
    self.company_id = str(company_id)

  async def fiscal_period(self, fiscal_period_id: UUID | str) -> dict[str, Any] | None:
    """The company's räkenskapsår; None when there is no such row or it cannot be read (a malformed id)."""
    result = await attempt(
      self.session,
      "SELECT * FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)",
      {"p": str(fiscal_period_id), "c": self.company_id},
    )
    return pg_row(result.first) if result.first is not None else None

  async def company_settings(self) -> dict[str, Any] | None:
    result = await self.session.execute(
      text("SELECT company_name, org_number, entity_type, address_line1, postal_code, city, email FROM company_settings WHERE company_id = CAST(:c AS uuid)"),
      {"c": self.company_id},
    )
    row = result.mappings().one_or_none()
    return pg_row(row) if row is not None else None
