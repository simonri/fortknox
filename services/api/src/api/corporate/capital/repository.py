"""Capital events' queries. Amounts are Decimal; ids and dates are text, as the services compare them."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.models.bookkeeping import FiscalPeriod
from api.models.closing import ArsredovisningNarrative
from api.models.corporate import Dividend, DividendDistribution, ShareholderContribution
from api.models.platform import CapitalChange, Ku20SpecificationNumber, Ku31Filing, Ku31SpecificationNumber
from api.models.tenancy import CompanySettings

_CONTRIBUTION = tuple(
  getattr(ShareholderContribution, name)
  for name in (
    "id party_id kind repays_contribution_id promised_on amount conditional decided_on decided_by decision_id document_id counter_account "
    + "journal_entry_id status note created_at"
  ).split()
)
_CHANGE = tuple(
  getattr(CapitalChange, name)
  for name in (
    "id kind decided_on decided_by decision_id document_id share_class_id share_count share_capital_amount price_per_share premium_amount "
    + "subscription_start subscription_end source_account purpose target_account allotments registered_on payment_entry_id registration_entry_id "
    + "status note created_at"
  ).split()
)
_DIVIDEND = tuple(
  getattr(Dividend, name)
  for name in (
    "id company_id decided_on decided_by decision_id document_id origin share_class_ids amount_per_share total_amount record_date "
    + "record_date_basis payment_date source_account prudence_confirmed equity_check status decision_entry_id payout_entry_id paid_on note created_at"
  ).split()
)
_KU31_FILING = tuple(
  getattr(Ku31Filing, name)
  for name in "famansforetag famansforetag_derived famansforetag_confirmed_at contact_name contact_phone contact_email last_generated_at".split()
)


def _row(mapping: Any) -> dict[str, Any]:
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


async def contributions(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_CONTRIBUTION).where(ShareholderContribution.company_id == company_id).order_by(ShareholderContribution.promised_on.desc())
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def insert_contribution(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(ShareholderContribution).values(company_id=company_id, **values).returning(ShareholderContribution.id)
  return str((await session.execute(statement)).scalar_one())


async def capital_changes(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_CHANGE).where(CapitalChange.company_id == company_id).order_by(CapitalChange.decided_on.desc())
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def capital_change(session: AsyncSession, company_id: UUID, change_id: str) -> dict[str, Any] | None:
  statement = select(*_CHANGE).where(CapitalChange.company_id == company_id, CapitalChange.id == UUID(change_id))
  row = (await session.execute(statement)).mappings().one_or_none()
  return _row(row) if row is not None else None


async def insert_capital_change(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(CapitalChange).values(company_id=company_id, **values).returning(CapitalChange.id)
  return str((await session.execute(statement)).scalar_one())


async def update_capital_change(session: AsyncSession, company_id: UUID, change_id: str, **values: Any) -> None:
  await session.execute(update(CapitalChange).where(CapitalChange.company_id == company_id, CapitalChange.id == UUID(change_id)).values(**values))


async def share_capital_settings(session: AsyncSession, company_id: UUID) -> tuple[Decimal | None, int | None]:
  """(aktiekapital, antal aktier) of the company settings."""
  statement = select(CompanySettings.aktiekapital, CompanySettings.antal_aktier).where(CompanySettings.company_id == company_id)
  row = (await session.execute(statement)).one_or_none()
  return (row.aktiekapital, row.antal_aktier) if row is not None else (None, None)


async def dividends(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  statement = select(*_DIVIDEND).where(Dividend.company_id == company_id).order_by(Dividend.decided_on.desc())
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def dividend(session: AsyncSession, company_id: UUID, dividend_id: str, *, lock: bool = False) -> dict[str, Any] | None:
  statement = select(*_DIVIDEND).where(Dividend.company_id == company_id, Dividend.id == UUID(dividend_id))
  row = (await session.execute(statement.with_for_update() if lock else statement)).mappings().one_or_none()
  return _row(row) if row is not None else None


async def insert_dividend(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(Dividend).values(company_id=company_id, **values).returning(Dividend.id)
  return str((await session.execute(statement)).scalar_one())


async def update_dividend(session: AsyncSession, company_id: UUID, dividend_id: str, *, while_status: str | None = None, **values: Any) -> bool:
  """Whether the update moved a row: with `while_status`, only while the dividend still has that status."""
  statement = update(Dividend).where(Dividend.company_id == company_id, Dividend.id == UUID(dividend_id))
  if while_status is not None:
    statement = statement.where(Dividend.status == while_status)
  return (await session.scalar(statement.values(**values).returning(Dividend.id))) is not None


async def linked_payout_entries(session: AsyncSession, company_id: UUID) -> set[str]:
  """The payout verifikat the dividends of the register point at."""
  statement = select(Dividend.payout_entry_id).where(Dividend.company_id == company_id, Dividend.payout_entry_id.is_not(None))
  return {str(entry_id) for entry_id in await session.scalars(statement)}


async def distributions(session: AsyncSession, company_id: UUID, dividend_ids: list[str]) -> list[dict[str, Any]]:
  row = DividendDistribution
  statement = select(row.dividend_id, row.party_id, row.share_count, row.amount, row.by_class).where(
    row.company_id == company_id, row.dividend_id.in_([UUID(id_) for id_ in dividend_ids])
  )
  return [_row(found) for found in (await session.execute(statement)).mappings()]


async def delete_distributions(session: AsyncSession, company_id: UUID, dividend_id: str) -> None:
  await session.execute(
    delete(DividendDistribution).where(DividendDistribution.company_id == company_id, DividendDistribution.dividend_id == UUID(dividend_id))
  )


async def insert_distributions(session: AsyncSession, company_id: UUID, dividend_id: str, rows: list[dict[str, Any]]) -> None:
  await session.execute(insert(DividendDistribution), [{"company_id": company_id, "dividend_id": UUID(dividend_id), **row} for row in rows])


async def last_period_before(session: AsyncSession, company_id: UUID, decided_on: str) -> tuple[str, str] | None:
  """(id, last day) of the last fiscal year ending before the day."""
  statement = (
    select(FiscalPeriod.id, FiscalPeriod.period_end)
    .where(FiscalPeriod.company_id == company_id, FiscalPeriod.period_end < date.fromisoformat(decided_on))
    .order_by(FiscalPeriod.period_end.desc())
    .limit(1)
  )
  row = (await session.execute(statement)).one_or_none()
  return (str(row.id), row.period_end.isoformat()) if row is not None else None


async def agm_date(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> date | None:
  """The årsstämma date recorded for the year's årsredovisning."""
  narrative = ArsredovisningNarrative
  return await session.scalar(select(narrative.agm_date).where(narrative.company_id == company_id, narrative.fiscal_period_id == UUID(fiscal_period_id)))


async def dividends_after(session: AsyncSession, company_id: UUID, day: str, exclude_dividend_id: str | None) -> list[Decimal]:
  """The dividends decided after the day, neither cancelled nor the excluded one."""
  statement = select(Dividend.total_amount).where(
    Dividend.company_id == company_id, Dividend.decided_on > date.fromisoformat(day), Dividend.status != "cancelled"
  )
  if exclude_dividend_id is not None:
    statement = statement.where(Dividend.id != UUID(exclude_dividend_id))
  return list(await session.scalars(statement))


async def free_fund_issues_after(session: AsyncSession, company_id: UUID, day: str) -> list[Decimal]:
  """The fondemissions taken from fritt eget kapital decided after the day, not cancelled."""
  statement = select(CapitalChange.share_capital_amount).where(
    CapitalChange.company_id == company_id,
    CapitalChange.kind == "fondemission",
    CapitalChange.decided_on > date.fromisoformat(day),
    CapitalChange.status != "cancelled",
    CapitalChange.source_account.in_(("2091", "2097")),
  )
  return list(await session.scalars(statement))


async def ku31_filing(session: AsyncSession, company_id: UUID, income_year: int) -> dict[str, Any] | None:
  statement = select(*_KU31_FILING).where(Ku31Filing.company_id == company_id, Ku31Filing.income_year == income_year)
  row = (await session.execute(statement)).mappings().one_or_none()
  return _row(row) if row is not None else None


async def insert_ku31_filing(session: AsyncSession, company_id: UUID, income_year: int, **values: Any) -> None:
  await session.execute(insert(Ku31Filing).values(company_id=company_id, income_year=income_year, **values))


async def update_ku31_filing(session: AsyncSession, company_id: UUID, income_year: int, **values: Any) -> None:
  await session.execute(update(Ku31Filing).where(Ku31Filing.company_id == company_id, Ku31Filing.income_year == income_year).values(**values))


# Field 570 per recipient and year, kept per form (KU31, KU20).
type SpecificationNumbers = type[Ku31SpecificationNumber | Ku20SpecificationNumber]


async def specification_numbers(session: AsyncSession, table: SpecificationNumbers, company_id: UUID, income_year: int) -> dict[str, int]:
  """Field 570 per party."""
  statement = select(table.party_id, table.specification_number).where(table.company_id == company_id, table.income_year == income_year)
  return {str(party_id): number for party_id, number in await session.execute(statement)}


async def insert_specification_number(
  session: AsyncSession, table: SpecificationNumbers, company_id: UUID, income_year: int, party_id: str, number: int
) -> bool:
  """False when the recipient or the number is already taken for the year."""
  values = {"company_id": company_id, "income_year": income_year, "party_id": UUID(party_id), "specification_number": number}
  return await session.scalar(pg_insert(table).values(**values).on_conflict_do_nothing().returning(table.id)) is not None
