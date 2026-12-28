"""Closing queries: the reads of the year-end accruals (lib/bokslut/accruals), of the asset register
(lib/bokslut/assets) and of the bokslut checklist (lib/bokslut/checklist.ts)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Date, delete, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.closing.rows import column_values
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.models.assets import Asset, AssetComponent, AssetTransitionSplit, AssetValueAdjustment, DepreciationSchedule, DepreciationScheduleComponent
from api.models.bookkeeping import AccrualSchedule, FiscalPeriod, FiscalPeriodTaxAdjustment, JournalEntry, JournalEntryStatus
from api.models.closing import BokslutChecklistItem, ForenklatArsbokslutInput
from api.models.import_export import SieImport
from api.models.invoicing import Invoice, InvoiceItem
from api.models.ledger import Account
from api.models.platform import K3Transition, NeDeclarationInput
from api.models.purchasing import SupplierInvoice
from api.models.salary import Employee, EmployeeBenefit, EmployeeBenefitType
from api.models.tax import TaxLossCarryforward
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
      return await fiscal_period_or_raise(session, company_id, period_id)
  except (ValueError, SQLAlchemyError):
    return None


async def fiscal_period_or_raise(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> PeriodRow | None:
  """The company's fiscal period, None when it is not there; a failed read raises."""
  row = (
    await session.execute(
      select(FiscalPeriod.id, FiscalPeriod.name, FiscalPeriod.period_start, FiscalPeriod.period_end).where(
        FiscalPeriod.id == fiscal_period_id, FiscalPeriod.company_id == company_id
      )
    )
  ).one_or_none()
  return PeriodRow(str(row.id), row.name, row.period_start.isoformat(), row.period_end.isoformat()) if row else None


async def disposition_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any] | None:
  """The fiscal period as the dispositions proposal answers it, None when it is not there or cannot be read."""
  try:
    period_id = UUID(str(fiscal_period_id))
    async with session.begin_nested():
      row = (await session.execute(select(FiscalPeriod).where(FiscalPeriod.id == period_id, FiscalPeriod.company_id == company_id))).scalar_one_or_none()
  except (ValueError, SQLAlchemyError):
    return None
  if row is None:
    return None
  return {
    "id": str(row.id),
    "name": row.name,
    "period_start": row.period_start.isoformat(),
    "period_end": row.period_end.isoformat(),
    "opening_balance_entry_id": str(row.opening_balance_entry_id) if row.opening_balance_entry_id else None,
    "previous_period_id": str(row.previous_period_id) if row.previous_period_id else None,
  }


async def fiscal_year_chain(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """{id, name, period_start, period_end} of every fiscal period of the company."""
  rows = await session.execute(
    select(FiscalPeriod.id, FiscalPeriod.name, FiscalPeriod.period_start, FiscalPeriod.period_end).where(FiscalPeriod.company_id == company_id)
  )
  return [{"id": str(row.id), "name": row.name, "period_start": row.period_start.isoformat(), "period_end": row.period_end.isoformat()} for row in rows]


async def holds_imported_history(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> bool:
  """Whether the period holds history imported from a previous bookkeeping system: an imported verifikat (SIE files and provider
  migrations alike), or an SIE import in place (a balances-only file brings no verifikat)."""
  entry = select(JournalEntry.id).where(
    JournalEntry.company_id == company_id, JournalEntry.fiscal_period_id == fiscal_period_id, JournalEntry.source_type == "import"
  )
  sie_import = select(SieImport.id).where(SieImport.company_id == company_id, SieImport.fiscal_period_id == fiscal_period_id, text(SIE_IMPORT_IN_PLACE_SQL))
  return bool(await session.scalar(select(or_(entry.exists(), sie_import.exists()))))


async def registered_asset_costs(session: AsyncSession, company_id: UUID, on_day: str) -> dict[str, Decimal]:
  """Per asset account, the cost of the registered assets acquired on or before the day and not disposed of by then."""
  day = date.fromisoformat(on_day)
  rows = await session.execute(
    select(Asset.bas_asset_account, func.sum(Asset.acquisition_cost).label("cost"))
    .where(Asset.company_id == company_id, Asset.acquisition_date <= day, or_(Asset.disposed_at.is_(None), Asset.disposed_at > day))
    .group_by(Asset.bas_asset_account)
  )
  return {row.bas_asset_account: row.cost for row in rows}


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


_FRESH = {"populate_existing": True}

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


async def asset_rows(session: AsyncSession, company_id: UUID, *, active_only: bool = False, asset_id: UUID | None = None) -> list[dict[str, Any]]:
  """The company's assets (or the one named) by acquisition date, each with its component register and its value
  adjustments. Read afresh: the posting RPCs and the kept triggers write these rows past the session."""
  query = select(Asset).where(Asset.company_id == company_id).order_by(Asset.acquisition_date, Asset.id)
  if active_only:
    query = query.where(Asset.disposed_at.is_(None))
  registered = select(AssetComponent).where(AssetComponent.company_id == company_id).order_by(AssetComponent.id)
  if asset_id is not None:
    query = query.where(Asset.id == asset_id)
    registered = registered.where(AssetComponent.asset_id == asset_id)
  assets = (await session.scalars(query, execution_options=_FRESH)).all()
  if not assets:
    return []

  components: dict[UUID, list[dict[str, Any]]] = {}
  for component in await session.scalars(registered, execution_options=_FRESH):
    components.setdefault(component.asset_id, []).append(column_values(component))
  adjustments: dict[str, list[dict[str, Any]]] = {}
  for adjustment in await asset_value_adjustments(session, company_id, asset_id=asset_id):
    adjustments.setdefault(adjustment["asset_id"], []).append(adjustment)
  return [{**column_values(asset), "components": components.get(asset.id, []), "value_adjustments": adjustments.get(str(asset.id), [])} for asset in assets]


async def asset_value_adjustments(session: AsyncSession, company_id: UUID, *, asset_id: UUID | None = None) -> list[dict[str, Any]]:
  """The posted value adjustments, each with its voucher's status (`journal_entry`) so a storno takes one out."""
  posted = (
    select(AssetValueAdjustment)
    .where(AssetValueAdjustment.company_id == company_id)
    .order_by(AssetValueAdjustment.id)
    .options(joinedload(AssetValueAdjustment.journal_entry))
  )
  if asset_id is not None:
    posted = posted.where(AssetValueAdjustment.asset_id == asset_id)
  return [
    {**column_values(adjustment, _ADJUSTMENT_COLUMNS), "journal_entry": {"status": adjustment.journal_entry.status.value}}
    for adjustment in await session.scalars(posted, execution_options=_FRESH)
  ]


def _typed(model: type[Asset] | type[AssetComponent], values: Mapping[str, Any]) -> dict[str, Any]:
  """Column values with the register's text dates as dates."""
  columns = model.__table__.columns
  return {name: date.fromisoformat(value) if isinstance(value, str) and isinstance(columns[name].type, Date) else value for name, value in values.items()}


async def insert_asset(session: AsyncSession, values: Mapping[str, Any]) -> UUID:
  return (await session.execute(insert(Asset).values(_typed(Asset, values)).returning(Asset.id))).scalar_one()


async def insert_asset_components(session: AsyncSession, rows: Sequence[Mapping[str, Any]]) -> None:
  await session.execute(insert(AssetComponent), [_typed(AssetComponent, row) for row in rows])


async def update_asset(session: AsyncSession, company_id: UUID, asset_id: UUID, values: Mapping[str, Any]) -> bool:
  """Whether the company has the asset (an update of no columns touches no row, as PostgREST answers one)."""
  if not values:
    return False
  written = await session.execute(
    update(Asset)
    .where(Asset.id == asset_id, Asset.company_id == company_id)
    .values(_typed(Asset, values))
    .returning(Asset.id)
    .execution_options(synchronize_session=False)
  )
  return written.scalar_one_or_none() is not None


async def update_asset_component(session: AsyncSession, company_id: UUID, asset_id: UUID, component_id: UUID, values: Mapping[str, Any]) -> None:
  await session.execute(
    update(AssetComponent)
    .where(AssetComponent.id == component_id, AssetComponent.asset_id == asset_id, AssetComponent.company_id == company_id)
    .values(_typed(AssetComponent, values))
    .execution_options(synchronize_session=False)
  )


async def delete_asset_components(session: AsyncSession, company_id: UUID, asset_id: UUID, component_ids: Sequence[UUID]) -> None:
  await session.execute(
    delete(AssetComponent)
    .where(AssetComponent.id.in_(component_ids), AssetComponent.asset_id == asset_id, AssetComponent.company_id == company_id)
    .execution_options(synchronize_session=False)
  )


async def development_expenditure_model(session: AsyncSession, company_id: UUID) -> str | None:
  """companies.development_expenditure_model (K3 18.7): 'expense', 'capitalise' or None while it is not chosen."""
  return (await session.execute(select(Company.development_expenditure_model).where(Company.id == company_id))).scalar_one()


async def development_policy(session: AsyncSession, company_id: UUID) -> tuple[str | None, str | None]:
  """(accounting_framework, development_expenditure_model) of the company, both None when it is not there."""
  row = (await session.execute(select(Company.accounting_framework, Company.development_expenditure_model).where(Company.id == company_id))).one_or_none()
  return (row.accounting_framework, row.development_expenditure_model) if row else (None, None)


async def holds_own_development(session: AsyncSession, company_id: UUID) -> bool:
  """Whether capitalised own development is on the register, not disposed of."""
  held = select(Asset.id).where(Asset.company_id == company_id, Asset.disposed_at.is_(None), Asset.own_development)
  return bool(await session.scalar(select(held.exists())))


async def asset_identification(session: AsyncSession, company_id: UUID, asset_id: UUID) -> dict[str, Any] | None:
  """The asset's category and what identifies it (BFNAR 2013:2 punkt 4.5)."""
  row = (
    await session.execute(
      select(
        Asset.id.label("asset_id"),
        Asset.category,
        Asset.fastighetsbeteckning,
        Asset.taxeringsvarde,
        Asset.registration_number,
        Asset.employee_benefit_id,
      ).where(Asset.company_id == company_id, Asset.id == asset_id)
    )
  ).one_or_none()
  return column_values(row, ("asset_id", "category", "fastighetsbeteckning", "taxeringsvarde", "registration_number", "employee_benefit_id")) if row else None


async def is_car_benefit(session: AsyncSession, company_id: UUID, benefit_id: UUID) -> bool:
  benefit = select(EmployeeBenefit.id).where(
    EmployeeBenefit.company_id == company_id, EmployeeBenefit.id == benefit_id, EmployeeBenefit.benefit_type == EmployeeBenefitType.CAR
  )
  return bool(await session.scalar(select(benefit.exists())))


async def car_benefits(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The company's bilförmåner with their employee, the latest first."""
  rows = await session.execute(
    select(EmployeeBenefit.id, EmployeeBenefit.description, EmployeeBenefit.valid_from, EmployeeBenefit.valid_to, Employee.first_name, Employee.last_name)
    .join(Employee, Employee.id == EmployeeBenefit.employee_id)
    .where(EmployeeBenefit.company_id == company_id, EmployeeBenefit.benefit_type == EmployeeBenefitType.CAR)
    .order_by(EmployeeBenefit.valid_from.desc())
    .limit(200)
  )
  return [
    {
      "employee_benefit_id": str(row.id),
      "description": row.description,
      "employee_name": " ".join(name for name in (row.first_name, row.last_name) if name).strip() or None,
      "valid_from": row.valid_from.isoformat(),
      "valid_to": row.valid_to.isoformat() if row.valid_to else None,
    }
    for row in rows
  ]


# ── The reversal of a component replacement or a nedskrivning ────


async def depreciated_since_replacement(session: AsyncSession, company_id: UUID, journal_entry_id: UUID) -> bool:
  """Whether depreciation is posted, for the year the voucher derecognised a component in or a later one, on its asset."""
  posted = (
    select(DepreciationSchedule.id)
    .join(FiscalPeriod, FiscalPeriod.id == DepreciationSchedule.fiscal_period_id)
    .join(AssetComponent, AssetComponent.asset_id == DepreciationSchedule.asset_id)
    .where(
      AssetComponent.company_id == company_id,
      AssetComponent.derecognition_journal_entry_id == journal_entry_id,
      DepreciationSchedule.company_id == company_id,
      DepreciationSchedule.journal_entry_id.is_not(None),
      FiscalPeriod.period_end >= AssetComponent.derecognised_at,
    )
  )
  return bool(await session.scalar(select(posted.exists())))


async def release_replaced_components(session: AsyncSession, company_id: UUID, journal_entry_id: UUID) -> None:
  await session.execute(
    update(AssetComponent)
    .where(AssetComponent.company_id == company_id, AssetComponent.derecognition_journal_entry_id == journal_entry_id)
    .values(derecognised_at=None, derecognition_journal_entry_id=None, derecognition_depreciation=0)
    .execution_options(synchronize_session=False)
  )


async def value_adjustment_built_upon(session: AsyncSession, company_id: UUID, journal_entry_id: UUID) -> bool:
  """Whether the asset the voucher wrote down (or up) was depreciated for a later year, adjusted again or disposed of.
  A voucher adjusts one asset on one day, on a row per component."""
  adjusted = (
    await session.execute(
      select(AssetValueAdjustment.asset_id, AssetValueAdjustment.adjustment_date)
      .where(AssetValueAdjustment.company_id == company_id, AssetValueAdjustment.journal_entry_id == journal_entry_id)
      .limit(1)
    )
  ).one_or_none()
  if adjusted is None:
    return False
  depreciation = (
    select(DepreciationSchedule.id)
    .join(FiscalPeriod, FiscalPeriod.id == DepreciationSchedule.fiscal_period_id)
    .where(
      DepreciationSchedule.company_id == company_id,
      DepreciationSchedule.asset_id == adjusted.asset_id,
      DepreciationSchedule.journal_entry_id.is_not(None),
      FiscalPeriod.period_start > adjusted.adjustment_date,
    )
  )
  adjustment = (
    select(AssetValueAdjustment.id)
    .join(JournalEntry, JournalEntry.id == AssetValueAdjustment.journal_entry_id)
    .where(
      AssetValueAdjustment.company_id == company_id,
      AssetValueAdjustment.asset_id == adjusted.asset_id,
      AssetValueAdjustment.adjustment_date > adjusted.adjustment_date,
      JournalEntry.status == JournalEntryStatus.POSTED,
    )
  )
  disposal = select(Asset.id).where(Asset.company_id == company_id, Asset.id == adjusted.asset_id, Asset.disposed_at.is_not(None))
  return bool(await session.scalar(select(or_(depreciation.exists(), adjustment.exists(), disposal.exists()))))


async def fiscal_period_spans(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """{id, period_start, period_end, is_closed, locked_at} of every fiscal period, oldest first."""
  columns = ("id", "period_start", "period_end", "is_closed", "locked_at")
  rows = await session.execute(
    select(*(getattr(FiscalPeriod, name) for name in columns)).where(FiscalPeriod.company_id == company_id).order_by(FiscalPeriod.period_start, FiscalPeriod.id)
  )
  return [column_values(row, columns) for row in rows]


async def k3_transition_date(session: AsyncSession, company_id: UUID) -> str | None:
  """The first day of the year the transition to K3 is started on, None when it is not started."""
  started = select(FiscalPeriod.period_start).join(K3Transition, K3Transition.fiscal_period_id == FiscalPeriod.id)
  start: date | None = await session.scalar(started.where(K3Transition.company_id == company_id))
  return start.isoformat() if start else None


async def asset_transition_splits(session: AsyncSession, company_id: UUID) -> dict[str, tuple[Decimal, Decimal]]:
  """asset id: (accumulated depreciation at the transition, acquisition cost) of each asset split at the transition to K3."""
  columns = (AssetTransitionSplit.asset_id, AssetTransitionSplit.carried_accumulated, AssetTransitionSplit.original_cost)
  rows = await session.execute(select(*columns).where(AssetTransitionSplit.company_id == company_id))
  return {str(row.asset_id): (row.carried_accumulated, row.original_cost) for row in rows}


async def fiscal_period_states(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """{period_end, is_closed, locked_at, closing_entry_id} of every fiscal period."""
  columns = ("period_end", "is_closed", "locked_at", "closing_entry_id")
  rows = await session.execute(select(*(getattr(FiscalPeriod, name) for name in columns)).where(FiscalPeriod.company_id == company_id))
  return [column_values(row, columns) for row in rows]


async def asset_depreciation_schedules(session: AsyncSession, company_id: UUID, asset_id: UUID) -> list[dict[str, Any]]:
  """{id, fiscal_period_id, planned_depreciation, journal_entry_id} of the asset's schedule rows, posted or not."""
  rows = await session.execute(
    select(DepreciationSchedule.id, DepreciationSchedule.fiscal_period_id, DepreciationSchedule.planned_depreciation, DepreciationSchedule.journal_entry_id)
    .where(DepreciationSchedule.company_id == company_id, DepreciationSchedule.asset_id == asset_id)
    .order_by(DepreciationSchedule.fiscal_period_id)
  )
  return [
    {
      "id": str(row.id),
      "fiscal_period_id": str(row.fiscal_period_id),
      "planned_depreciation": row.planned_depreciation,
      "journal_entry_id": str(row.journal_entry_id) if row.journal_entry_id else None,
    }
    for row in rows
  ]


async def period_depreciation_schedules(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, dict[str, Any]]:
  """asset id: {id, journal_entry_id} of the period's schedule rows, posted or not."""
  rows = await session.execute(
    select(DepreciationSchedule.id, DepreciationSchedule.asset_id, DepreciationSchedule.journal_entry_id).where(
      DepreciationSchedule.company_id == company_id, DepreciationSchedule.fiscal_period_id == fiscal_period_id
    )
  )
  return {str(row.asset_id): {"id": str(row.id), "journal_entry_id": str(row.journal_entry_id) if row.journal_entry_id else None} for row in rows}


async def posted_depreciation_schedules(session: AsyncSession, company_id: UUID, *, except_period_id: UUID) -> list[dict[str, Any]]:
  """{id, asset_id, fiscal_period_id, planned_depreciation, period_start, period_end} of every posted schedule row outside
  the given period."""
  rows = await session.execute(
    select(
      DepreciationSchedule.id,
      DepreciationSchedule.asset_id,
      DepreciationSchedule.fiscal_period_id,
      DepreciationSchedule.planned_depreciation,
      FiscalPeriod.period_start,
      FiscalPeriod.period_end,
    )
    .join(FiscalPeriod, FiscalPeriod.id == DepreciationSchedule.fiscal_period_id)
    .where(
      DepreciationSchedule.company_id == company_id,
      DepreciationSchedule.fiscal_period_id != except_period_id,
      DepreciationSchedule.journal_entry_id.is_not(None),
    )
    .order_by(DepreciationSchedule.id)
  )
  return [
    {
      "id": str(row.id),
      "asset_id": str(row.asset_id),
      "fiscal_period_id": str(row.fiscal_period_id),
      "planned_depreciation": row.planned_depreciation,
      "period_start": row.period_start.isoformat(),
      "period_end": row.period_end.isoformat(),
    }
    for row in rows
  ]


async def posted_schedules_of_assets(
  session: AsyncSession, company_id: UUID, asset_ids: Sequence[UUID], *, fiscal_period_id: UUID | None = None
) -> list[dict[str, Any]]:
  """{id, asset_id, planned_depreciation, period_end} of the assets' posted schedule rows, of one fiscal period or all."""
  query = (
    select(DepreciationSchedule.id, DepreciationSchedule.asset_id, DepreciationSchedule.planned_depreciation, FiscalPeriod.period_end)
    .join(FiscalPeriod, FiscalPeriod.id == DepreciationSchedule.fiscal_period_id)
    .where(
      DepreciationSchedule.company_id == company_id,
      DepreciationSchedule.asset_id.in_(asset_ids),
      DepreciationSchedule.journal_entry_id.is_not(None),
    )
    .order_by(DepreciationSchedule.id)
  )
  if fiscal_period_id is not None:
    query = query.where(DepreciationSchedule.fiscal_period_id == fiscal_period_id)
  return [
    {
      "id": str(row.id),
      "asset_id": str(row.asset_id),
      "planned_depreciation": row.planned_depreciation,
      "period_end": row.period_end.isoformat(),
    }
    for row in await session.execute(query)
  ]


async def depreciation_schedule_splits(session: AsyncSession, company_id: UUID, schedule_ids: Sequence[UUID]) -> Sequence[tuple[UUID, UUID, Decimal]]:
  """(schedule id, component id, amount) of the given schedules' split rows."""
  if not schedule_ids:
    return []
  rows = await session.execute(
    select(DepreciationScheduleComponent.schedule_id, DepreciationScheduleComponent.component_id, DepreciationScheduleComponent.amount)
    .where(DepreciationScheduleComponent.company_id == company_id, DepreciationScheduleComponent.schedule_id.in_(set(schedule_ids)))
    .order_by(DepreciationScheduleComponent.schedule_id, DepreciationScheduleComponent.component_id)
  )
  return [(row.schedule_id, row.component_id, row.amount) for row in rows]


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


async def add_chart_account(session: AsyncSession, values: Mapping[str, Any]) -> None:
  """Add an account to the company's chart. One already there (another request added it) stands as it is."""
  await session.execute(pg_insert(Account).values(**values).on_conflict_do_nothing(index_elements=["company_id", "account_number"]))


# ── The skattemässiga avskrivning ────────────────────────────────

_TAX_PERIOD_COLUMNS = (
  "id",
  "name",
  "period_start",
  "period_end",
  "previous_period_id",
  "tax_depreciation_method",
  "tax_depreciation_rule",
  "tax_depreciation_opening_value",
  "tax_depreciation_base",
  "tax_depreciation_deduction",
  "tax_depreciation_closing_value",
  "tax_depreciation_calculation",
)


async def tax_depreciation_periods(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every fiscal period with its saved tax depreciation election, oldest first."""
  rows = await session.execute(
    select(*(getattr(FiscalPeriod, name) for name in _TAX_PERIOD_COLUMNS))
    .where(FiscalPeriod.company_id == company_id)
    .order_by(FiscalPeriod.period_start, FiscalPeriod.id)
  )
  return [column_values(row, _TAX_PERIOD_COLUMNS) for row in rows]


async def save_tax_depreciation(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, values: Mapping[str, Any]) -> bool:
  """Write the election to the fiscal period: False when the period is closed, locked or has its closing entry."""
  saved = await session.execute(
    update(FiscalPeriod)
    .where(
      FiscalPeriod.id == fiscal_period_id,
      FiscalPeriod.company_id == company_id,
      FiscalPeriod.is_closed.is_(False),
      FiscalPeriod.locked_at.is_(None),
      FiscalPeriod.closing_entry_id.is_(None),
    )
    .values(**values)
    .returning(FiscalPeriod.id)
  )
  return saved.scalar_one_or_none() is not None


# ── The bokslut checklist ────────────────────────────────────────

_CHECKLIST_COLUMNS = ("item_key", "state", "note", "done_by", "done_at", "updated_by", "updated_at")


async def checklist_rows(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> list[dict[str, Any]]:
  """The stored state of the checklist items somebody has touched."""
  rows = await session.execute(
    select(*(getattr(BokslutChecklistItem, name) for name in _CHECKLIST_COLUMNS)).where(
      BokslutChecklistItem.company_id == company_id, BokslutChecklistItem.fiscal_period_id == fiscal_period_id
    )
  )
  return [column_values(row, _CHECKLIST_COLUMNS) for row in rows]


async def upsert_checklist_item(session: AsyncSession, values: Mapping[str, Any]) -> dict[str, Any]:
  """Store one item's state and return the row."""
  inserted = pg_insert(BokslutChecklistItem).values(**values)
  upserted = inserted.on_conflict_do_update(
    index_elements=["company_id", "fiscal_period_id", "item_key"], set_={name: inserted.excluded[name] for name in values}
  )
  row = (await session.execute(upserted.returning(*(getattr(BokslutChecklistItem, name) for name in _CHECKLIST_COLUMNS)))).one()
  return column_values(row, _CHECKLIST_COLUMNS)


# ── The year's tax adjustments ───────────────────────────────────


async def upsert_tax_adjustments(session: AsyncSession, rows: Sequence[Mapping[str, Any]]) -> None:
  """Store the year's adjustments by source_key, replacing the ones already saved. Every row names the same columns."""
  inserted = pg_insert(FiscalPeriodTaxAdjustment).values([dict(row) for row in rows])
  await session.execute(
    inserted.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id", "source_key"], set_={name: inserted.excluded[name] for name in rows[0]})
  )


async def loss_carryforward_of_period(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> TaxLossCarryforward | None:
  """The underskottsregister's row for the fiscal year, None when the year has none."""
  return (
    await session.execute(
      select(TaxLossCarryforward).where(TaxLossCarryforward.company_id == company_id, TaxLossCarryforward.fiscal_period_id == fiscal_period_id)
    )
  ).scalar_one_or_none()


# ── The NE-bilaga's inputs ───────────────────────────────────────


async def ne_declaration_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> dict[str, Any] | None:
  """What the owner entered for the year's NE-bilaga, None when nothing is saved."""
  return (
    await session.execute(
      select(NeDeclarationInput.inputs).where(NeDeclarationInput.company_id == company_id, NeDeclarationInput.fiscal_period_id == fiscal_period_id)
    )
  ).scalar_one_or_none()


async def upsert_ne_declaration_inputs(session: AsyncSession, values: Mapping[str, Any]) -> dict[str, Any]:
  """Replace the year's NE-bilaga inputs and return them as stored."""
  inserted = pg_insert(NeDeclarationInput).values(**values)
  upserted = inserted.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id"], set_={name: inserted.excluded[name] for name in values})
  return (await session.execute(upserted.returning(NeDeclarationInput.inputs))).scalar_one()


async def period_ending_before(session: AsyncSession, company_id: UUID, day: str) -> PeriodRow | None:
  """The company's last fiscal period that ended before the day."""
  row = (
    await session.execute(
      select(FiscalPeriod.id, FiscalPeriod.name, FiscalPeriod.period_start, FiscalPeriod.period_end)
      .where(FiscalPeriod.company_id == company_id, FiscalPeriod.period_end < date.fromisoformat(day))
      .order_by(FiscalPeriod.period_end.desc())
      .limit(1)
    )
  ).one_or_none()
  return PeriodRow(str(row.id), row.name, row.period_start.isoformat(), row.period_end.isoformat()) if row else None


# ── The förenklat årsbokslut ─────────────────────────────────────


@dataclass(frozen=True)
class StatementPeriodRow(PeriodRow):
  is_closed: bool
  previous_period_id: str | None


async def statement_period(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> StatementPeriodRow | None:
  """The company's fiscal period with what finds its comparison year, None when it is not there."""
  row = (
    await session.execute(
      select(
        FiscalPeriod.id, FiscalPeriod.name, FiscalPeriod.period_start, FiscalPeriod.period_end, FiscalPeriod.is_closed, FiscalPeriod.previous_period_id
      ).where(FiscalPeriod.id == fiscal_period_id, FiscalPeriod.company_id == company_id)
    )
  ).one_or_none()
  if row is None:
    return None
  return StatementPeriodRow(
    str(row.id),
    row.name,
    row.period_start.isoformat(),
    row.period_end.isoformat(),
    bool(row.is_closed),
    str(row.previous_period_id) if row.previous_period_id else None,
  )


async def forenklat_arsbokslut_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> ForenklatArsbokslutInput | None:
  """The year's stored inputs, read fresh: the upsert below goes past the identity map."""
  return (
    await session.execute(
      select(ForenklatArsbokslutInput)
      .where(ForenklatArsbokslutInput.company_id == company_id, ForenklatArsbokslutInput.fiscal_period_id == fiscal_period_id)
      .execution_options(populate_existing=True)
    )
  ).scalar_one_or_none()


async def upsert_forenklat_arsbokslut_inputs(session: AsyncSession, values: Mapping[str, Any]) -> ForenklatArsbokslutInput:
  """Store the year's inputs and return the row."""
  inserted = pg_insert(ForenklatArsbokslutInput).values(**values)
  upserted = inserted.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id"], set_={name: inserted.excluded[name] for name in values})
  return (await session.execute(upserted.returning(ForenklatArsbokslutInput).execution_options(populate_existing=True))).scalar_one()


async def invoices_with_revenue_account(session: AsyncSession, company_id: UUID, invoice_ids: Sequence[UUID], account_number: str) -> set[str]:
  """Those of the company's invoices with a line booked on the revenue account."""
  rows = await session.scalars(
    select(InvoiceItem.invoice_id)
    .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
    .where(Invoice.company_id == company_id, InvoiceItem.invoice_id.in_(invoice_ids), InvoiceItem.revenue_account == account_number)
    .distinct()
  )
  return {str(invoice_id) for invoice_id in rows}
