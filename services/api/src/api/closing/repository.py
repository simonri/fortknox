"""Closing queries: the reads of the year-end accruals (lib/bokslut/accruals) and of the asset register (lib/bokslut/assets)."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from api.closing.rows import column_values
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.models.assets import Asset, AssetComponent, AssetValueAdjustment
from api.models.bookkeeping import AccrualSchedule, FiscalPeriod
from api.models.invoicing import Invoice
from api.models.ledger import Account
from api.models.purchasing import SupplierInvoice
from api.models.tenancy import Company


@dataclass(frozen=True)
class PeriodRow:
  id: str
  name: str
  period_start: str
  period_end: str


@dataclass(frozen=True)
class AccrualCandidate:
  """An invoice of the period as the periodisering detector reads it, customer and supplier invoices alike."""

  id: str
  number: str | None
  subtotal: Decimal
  currency: str | None
  subtotal_sek: Decimal | None
  notes: str | None
  party_name: str | None
  item_descriptions: tuple[str, ...]
  # Supplier invoices only: a customer invoice carries no expense accounts.
  item_accounts: tuple[str, ...] = ()


async def fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: Any) -> PeriodRow | None:
  """The company's fiscal period, None when it is not there or cannot be read (an id that is no uuid included): the
  callers answer both alike."""
  try:
    period_id = UUID(str(fiscal_period_id))
    async with session.begin_nested():
      row = (
        await session.execute(
          select(FiscalPeriod.id, FiscalPeriod.name, FiscalPeriod.period_start, FiscalPeriod.period_end).where(
            FiscalPeriod.id == period_id, FiscalPeriod.company_id == company_id
          )
        )
      ).one_or_none()
  except (ValueError, SQLAlchemyError):
    return None
  return PeriodRow(str(row.id), row.name, row.period_start.isoformat(), row.period_end.isoformat()) if row else None


async def company_accounting_framework(session: AsyncSession, company_id: UUID) -> str | None:
  """companies.accounting_framework, None when it cannot be read."""
  try:
    async with session.begin_nested():
      return (await session.execute(select(Company.accounting_framework).where(Company.id == company_id))).scalar_one_or_none()
  except SQLAlchemyError:
    return None


async def company_entity_type(session: AsyncSession, company_id: UUID) -> str | None:
  """companies.entity_type, None when it cannot be read."""
  try:
    async with session.begin_nested():
      return (await session.execute(select(Company.entity_type).where(Company.id == company_id))).scalar_one_or_none()
  except SQLAlchemyError:
    return None


async def invoices_with_accrual_schedule(session: AsyncSession, company_id: UUID) -> tuple[set[str], set[str]]:
  """(customer invoice ids, supplier invoice ids) that a löpande accrual schedule already periodises. A cancelled
  schedule does not count: its invoice was credited."""
  rows = (
    await session.execute(
      select(AccrualSchedule.invoice_id, AccrualSchedule.supplier_invoice_id).where(
        AccrualSchedule.company_id == company_id, AccrualSchedule.status != "cancelled"
      )
    )
  ).all()
  return {str(row.invoice_id) for row in rows if row.invoice_id}, {str(row.supplier_invoice_id) for row in rows if row.supplier_invoice_id}


async def accrual_candidate_invoices(session: AsyncSession, company_id: UUID, period_start: str, period_end: str) -> Sequence[AccrualCandidate]:
  """Customer invoices dated within the period that are really issued (owed or paid). Drafts have not moved through the
  engine; proformas, delivery notes and quotes are never booked, so there is no revenue to periodise."""
  rows = await session.scalars(
    select(Invoice)
    .options(joinedload(Invoice.customer), selectinload(Invoice.items))
    .where(
      Invoice.company_id == company_id,
      Invoice.document_type == "invoice",
      Invoice.invoice_date.between(date.fromisoformat(period_start), date.fromisoformat(period_end)),
      Invoice.status.in_([*OWED_INVOICE_STATUSES, "paid"]),
    )
    .order_by(Invoice.invoice_date, Invoice.id)
  )
  return [
    AccrualCandidate(
      id=str(row.id),
      number=row.invoice_number,
      subtotal=row.subtotal or Decimal(0),
      currency=row.currency,
      subtotal_sek=row.subtotal_sek,
      notes=row.notes,
      party_name=row.customer.name if row.customer else None,
      item_descriptions=tuple(item.description for item in sorted(row.items, key=lambda item: item.sort_order or 0)),
    )
    for row in rows
  ]


async def accrual_candidate_supplier_invoices(session: AsyncSession, company_id: UUID, period_start: str, period_end: str) -> Sequence[AccrualCandidate]:
  """Supplier invoices dated within the period that are approved or paid (their registration entry exists)."""
  rows = await session.scalars(
    select(SupplierInvoice)
    .options(joinedload(SupplierInvoice.supplier), selectinload(SupplierInvoice.items))
    .where(
      SupplierInvoice.company_id == company_id,
      SupplierInvoice.invoice_date.between(date.fromisoformat(period_start), date.fromisoformat(period_end)),
      SupplierInvoice.status.in_(["approved", "partially_paid", "paid"]),
    )
    .order_by(SupplierInvoice.invoice_date, SupplierInvoice.id)
  )
  candidates = []
  for row in rows:
    items = sorted(row.items, key=lambda item: item.sort_order)
    candidates.append(
      AccrualCandidate(
        id=str(row.id),
        number=row.supplier_invoice_number,
        subtotal=row.subtotal or Decimal(0),
        currency=row.currency,
        subtotal_sek=row.subtotal_sek,
        notes=row.notes,
        party_name=row.supplier.name if row.supplier else None,
        item_descriptions=tuple(item.description for item in items),
        item_accounts=tuple(item.account_number for item in items),
      )
    )
  return candidates


_ADJUSTMENT_COLUMNS = (
  "id",
  "asset_id",
  "component_id",
  "kind",
  "adjustment_date",
  "fiscal_period_id",
  "amount",
  "recoverable_amount",
  "reason",
  "expense_account",
  "accumulated_account",
  "journal_entry_id",
  "created_at",
)


async def asset_rows(session: AsyncSession, company_id: UUID, *, active_only: bool = False) -> list[dict[str, Any]]:
  query = select(Asset).where(Asset.company_id == company_id).order_by(Asset.acquisition_date, Asset.id)
  assets = (await session.scalars(query.where(Asset.disposed_at.is_(None)) if active_only else query)).all()
  if not assets:
    return []

  components: dict[UUID, list[dict[str, Any]]] = {}
  for component in await session.scalars(select(AssetComponent).where(AssetComponent.company_id == company_id).order_by(AssetComponent.id)):
    components.setdefault(component.asset_id, []).append(column_values(component))
  adjustments: dict[UUID, list[dict[str, Any]]] = {}
  posted = (
    select(AssetValueAdjustment)
    .where(AssetValueAdjustment.company_id == company_id)
    .order_by(AssetValueAdjustment.id)
    .options(joinedload(AssetValueAdjustment.journal_entry))
  )
  for adjustment in await session.scalars(posted):
    adjustments.setdefault(adjustment.asset_id, []).append(
      {**column_values(adjustment, _ADJUSTMENT_COLUMNS), "journal_entry": {"status": adjustment.journal_entry.status.value}}
    )
  return [{**column_values(asset), "components": components.get(asset.id, []), "value_adjustments": adjustments.get(asset.id, [])} for asset in assets]


async def open_asset_account_triples(session: AsyncSession, company_id: UUID, category: str) -> list[dict[str, str]]:
  """{asset, accumulated, expense} of the category's latest registered assets still on the books, newest first."""
  rows = await session.execute(
    select(Asset.bas_asset_account, Asset.bas_accumulated_account, Asset.bas_expense_account)
    .where(Asset.company_id == company_id, Asset.category == category, Asset.disposed_at.is_(None))
    .order_by(Asset.created_at.desc())
    .limit(20)
  )
  return [{"asset": row.bas_asset_account, "accumulated": row.bas_accumulated_account, "expense": row.bas_expense_account} for row in rows]


async def chart_account_states(session: AsyncSession, company_id: UUID, numbers: Sequence[str]) -> dict[str, bool]:
  """account number: is it active, for the given numbers the company's chart has."""
  rows = await session.execute(
    select(Account.account_number, Account.is_active).where(Account.company_id == company_id, Account.account_number.in_(set(numbers)))
  )
  return {row.account_number: row.is_active is not False for row in rows}
