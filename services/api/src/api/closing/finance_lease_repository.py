"""Queries of the lessee's register of finansiella leasingavtal (finance_leases) and of the years booked for it
(finance_lease_postings)."""

from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.rows import column_values
from api.models.platform import FinanceLease, FinanceLeasePosting

_TERMS = (
  "name",
  "start_date",
  "fair_value",
  "payment",
  "number_of_payments",
  "periods_per_year",
  "payments_in_advance",
  "guaranteed_residual",
  "annual_rate_percent",
  "direct_costs",
  "useful_life_months",
  "ownership_transfers",
  "asset_account",
  "accumulated_depreciation_account",
  "liability_account",
  "lease_cost_account",
  "interest_account",
  "accrued_interest_account",
  "depreciation_account",
  "direct_cost_account",
)
_COLUMNS = ("id", "company_id", *_TERMS, "initial_entry_id", "created_at")
_ATTRIBUTES = [getattr(FinanceLease, name) for name in _COLUMNS]


async def finance_leases(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The company's leases, by their start."""
  rows = await session.execute(
    select(*_ATTRIBUTES).where(FinanceLease.company_id == company_id).order_by(FinanceLease.start_date, FinanceLease.created_at, FinanceLease.id)
  )
  return [column_values(row, _COLUMNS) for row in rows]


async def finance_lease(session: AsyncSession, company_id: UUID, lease_id: UUID) -> dict[str, Any] | None:
  row = (await session.execute(select(*_ATTRIBUTES).where(FinanceLease.company_id == company_id, FinanceLease.id == lease_id))).one_or_none()
  return column_values(row, _COLUMNS) if row else None


async def insert_finance_lease(session: AsyncSession, company_id: UUID, user_id: UUID, terms: Mapping[str, Any]) -> dict[str, Any]:
  values = {name: terms[name] for name in _TERMS} | {"start_date": date.fromisoformat(terms["start_date"])}
  row = (await session.execute(insert(FinanceLease).values(company_id=company_id, user_id=user_id, **values).returning(*_ATTRIBUTES))).one()
  return column_values(row, _COLUMNS)


async def link_initial_entry(session: AsyncSession, company_id: UUID, lease_id: str, entry_id: str) -> None:
  await session.execute(
    update(FinanceLease).where(FinanceLease.company_id == company_id, FinanceLease.id == UUID(lease_id)).values(initial_entry_id=UUID(entry_id))
  )


async def year_is_posted(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> bool:
  posting = select(FinanceLeasePosting.id).where(FinanceLeasePosting.company_id == company_id, FinanceLeasePosting.fiscal_period_id == fiscal_period_id)
  return await session.scalar(posting) is not None


async def record_posted_year(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, entry_id: str | None) -> None:
  await session.execute(
    insert(FinanceLeasePosting).values(company_id=company_id, fiscal_period_id=fiscal_period_id, journal_entry_id=UUID(entry_id) if entry_id else None)
  )
