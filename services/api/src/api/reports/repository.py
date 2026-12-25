"""The company, member and fiscal period rows the report routes read."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.invoices.rows import select_one


class ReportRepository:
  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  async def company_settings(self, company_id: UUID | str) -> dict[str, Any] | None:
    return await select_one(self.session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})

  async def company_name(self, company_id: UUID | str) -> str:
    """The company name of a download filename; empty when there are no settings."""
    row = await self.company_settings(company_id)
    return (row or {}).get("company_name") or ""

  async def company(self, company_id: UUID | str) -> dict[str, Any] | None:
    return await select_one(self.session, "SELECT name, org_number FROM companies WHERE id = CAST(:c AS uuid)", {"c": str(company_id)})

  async def fiscal_period(self, company_id: UUID | str, period_id: str) -> dict[str, Any] | None:
    """The period, or None when the company has none by that id (an id that is no uuid included)."""
    if not is_uuid(period_id):
      return None
    return await select_one(
      self.session,
      "SELECT * FROM fiscal_periods WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": period_id, "c": str(company_id)},
    )

  async def readable_fiscal_period(self, company_id: UUID | str, period_id: str) -> dict[str, Any] | None:
    """fiscal_period for the routes that threw the read's error: an id that is no uuid is a failure, not a stale year."""
    if not is_uuid(period_id):
      raise db_error({"message": f'invalid input syntax for type uuid: "{period_id}"', "code": "22P02"}, None)
    return await self.fiscal_period(company_id, period_id)

  async def customer(self, company_id: UUID | str, customer_id: str) -> dict[str, Any] | None:
    return await select_one(
      self.session,
      "SELECT id, name FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": customer_id, "c": str(company_id)},
    )

  async def supplier(self, company_id: UUID | str, supplier_id: str) -> dict[str, Any] | None:
    return await select_one(
      self.session,
      "SELECT id, name FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": supplier_id, "c": str(company_id)},
    )

  async def account(self, company_id: UUID | str, account_number: str) -> dict[str, Any] | None:
    return await select_one(
      self.session,
      "SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :a",
      {"c": str(company_id), "a": account_number},
    )

  async def member_role(self, company_id: UUID | str, user_id: UUID | str) -> str | None:
    row = await select_one(
      self.session,
      "SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)",
      {"c": str(company_id), "u": str(user_id)},
    )
    return row["role"] if row else None
