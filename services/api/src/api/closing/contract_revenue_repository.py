"""Queries of the pågående uppdrag (contract_revenue_contracts), the company's method and adjustment account
(contract_revenue_settings) and that account's row of the chart."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing.rows import column_values
from api.models.ledger import Account
from api.models.platform import ContractRevenueContract, ContractRevenueSetting
from api.money import from_double, to_double

_SETTINGS = ("method", "revenue_account")
_FIGURES = (
  "contract_value",
  "expected_total_cost",
  "costs_to_date",
  "billed_to_date",
  "retained_amounts",
  "stated_grade",
  "reimbursable_costs",
  "value_worked",
)
_CONTRACT = (
  "id",
  "company_id",
  "name",
  "kind",
  "figures_as_of",
  "contract_value",
  "expected_total_cost",
  "costs_to_date",
  "billed_to_date",
  "retained_amounts",
  "reliable_outcome",
  "grade_method",
  "stated_grade",
  "reimbursable_costs",
  "value_worked",
  "substantially_complete",
  "created_at",
)
_CONTRACT_COLUMNS = [getattr(ContractRevenueContract, name) for name in _CONTRACT]
_ACCOUNT = ("account_number", "account_name", "account_class", "default_vat_rate", "default_vat_treatment", "vat_box")


async def settings(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  statement = select(ContractRevenueSetting.method, ContractRevenueSetting.revenue_account).where(ContractRevenueSetting.company_id == company_id)
  row = (await session.execute(statement)).one_or_none()
  return column_values(row, _SETTINGS) if row else None


async def save_settings(session: AsyncSession, company_id: UUID, user_id: UUID, *, method: str, revenue_account: str) -> dict[str, Any]:
  """Insert or replace the company's settings, in the name of `user_id`."""
  values = {"user_id": user_id, "method": method, "revenue_account": revenue_account}
  statement = pg_insert(ContractRevenueSetting).values(company_id=company_id, **values)
  statement = statement.on_conflict_do_update(index_elements=["company_id"], set_={name: statement.excluded[name] for name in values})
  row = (await session.execute(statement.returning(ContractRevenueSetting.method, ContractRevenueSetting.revenue_account))).one()
  return column_values(row, _SETTINGS)


async def delete_settings(session: AsyncSession, company_id: UUID) -> bool:
  """Whether there was anything to delete."""
  statement = delete(ContractRevenueSetting).where(ContractRevenueSetting.company_id == company_id).returning(ContractRevenueSetting.id)
  return (await session.execute(statement.execution_options(synchronize_session=False))).scalar_one_or_none() is not None


async def chart_account(session: AsyncSession, company_id: UUID, account_number: str) -> dict[str, Any] | None:
  """How the chart configures the account for the momsdeklaration."""
  columns = [getattr(Account, name) for name in _ACCOUNT]
  row = (await session.execute(select(*columns).where(Account.company_id == company_id, Account.account_number == account_number))).one_or_none()
  return column_values(row, _ACCOUNT) if row else None


async def pin_outside_vat(session: AsyncSession, company_id: UUID, account_number: str) -> None:
  """Momssats 0 (ingen moms), which no ruta reads."""
  statement = update(Account).where(Account.company_id == company_id, Account.account_number == account_number).values(default_vat_rate=Decimal(0))
  await session.execute(statement.execution_options(synchronize_session=False))


async def account_in_use(session: AsyncSession, company_id: UUID, account_number: str) -> bool:
  """Whether the account carries a posted line outside the register's own verifikat."""
  return bool(await session.scalar(select(func.public.contract_revenue_account_in_use(company_id, account_number))))


async def contracts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_CONTRACT_COLUMNS).where(ContractRevenueContract.company_id == company_id).order_by(ContractRevenueContract.created_at)
  return [column_values(row, _CONTRACT) for row in await session.execute(statement)]


def _stated(figures: Mapping[str, Any]) -> dict[str, Any]:
  """What the company states of an uppdrag, as the columns take it."""
  stated = {name: figures[name] for name in _CONTRACT if name not in ("id", "company_id", "created_at")}
  numbers = {name: None if stated[name] is None else from_double(to_double(stated[name])) for name in _FIGURES}
  return {**stated, **numbers, "figures_as_of": date.fromisoformat(stated["figures_as_of"])}


async def insert_contract(session: AsyncSession, company_id: UUID, user_id: UUID, figures: Mapping[str, Any]) -> dict[str, Any]:
  statement = insert(ContractRevenueContract).values(company_id=company_id, user_id=user_id, **_stated(figures)).returning(*_CONTRACT_COLUMNS)
  return column_values((await session.execute(statement)).one(), _CONTRACT)


async def update_contract(session: AsyncSession, company_id: UUID, contract_id: UUID, figures: Mapping[str, Any]) -> dict[str, Any] | None:
  statement = (
    update(ContractRevenueContract)
    .where(ContractRevenueContract.company_id == company_id, ContractRevenueContract.id == contract_id)
    .values(**_stated(figures))
    .returning(*_CONTRACT_COLUMNS)
    .execution_options(synchronize_session=False)
  )
  row = (await session.execute(statement)).one_or_none()
  return column_values(row, _CONTRACT) if row else None


async def delete_contract(session: AsyncSession, company_id: UUID, contract_id: UUID) -> bool:
  """Whether there was such an uppdrag."""
  statement = delete(ContractRevenueContract).where(ContractRevenueContract.company_id == company_id, ContractRevenueContract.id == contract_id)
  deleted = await session.execute(statement.returning(ContractRevenueContract.id).execution_options(synchronize_session=False))
  return deleted.scalar_one_or_none() is not None
