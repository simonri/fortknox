"""Annual report queries."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Date, DateTime, null, or_, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.asset_note_figures import PostedScheduleRow, TransitionSplitOpening
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.closing.rows import column_values
from api.common.js_json import to_js_value
from api.common.zod import js_trim
from api.models.assets import AssetTransitionSplit, DepreciationSchedule
from api.models.bookkeeping import FiscalPeriod
from api.models.closing import AnnualReportProfile, AnnualReportVersion, ArsredovisningNarrative, ArsredovisningSignatureRequest
from api.models.import_export import SieImport
from api.models.salary import Employee
from api.models.tenancy import Company, CompanySettings


async def transition_split_openings(session: AsyncSession, company_id: UUID) -> list[TransitionSplitOpening]:
  """The company's K3 transition splits."""
  rows = await session.scalars(select(AssetTransitionSplit).where(AssetTransitionSplit.company_id == company_id).order_by(AssetTransitionSplit.asset_id))
  return [
    TransitionSplitOpening(
      asset_id=str(row.asset_id),
      split_date=row.split_date.isoformat(),
      original_cost=row.original_cost,
      original_opening=row.original_opening,
      original_opening_date=row.original_opening_date.isoformat() if row.original_opening_date else None,
      original_salvage=row.original_salvage,
    )
    for row in rows
  ]


async def posted_schedules(session: AsyncSession, company_id: UUID) -> list[PostedScheduleRow]:
  """Posted (journal-linked) schedule rows for the whole company."""
  rows = await session.scalars(
    select(DepreciationSchedule)
    .where(DepreciationSchedule.company_id == company_id, DepreciationSchedule.journal_entry_id.is_not(None))
    .order_by(DepreciationSchedule.id)
  )
  return [PostedScheduleRow(str(row.asset_id), str(row.fiscal_period_id), row.planned_depreciation, str(row.journal_entry_id)) for row in rows]


async def opening_balance_entry_ids(session: AsyncSession, company_id: UUID, fiscal_period_ids: Sequence[UUID]) -> dict[str, str | None]:
  """The ingående balans verifikat of each fiscal year, by fiscal period id."""
  rows = await session.execute(
    select(FiscalPeriod.id, FiscalPeriod.opening_balance_entry_id).where(FiscalPeriod.company_id == company_id, FiscalPeriod.id.in_(fiscal_period_ids))
  )
  return {str(period_id): str(entry_id) if entry_id else None for period_id, entry_id in rows}


@dataclass(frozen=True)
class FiscalYear:
  id: str
  name: str
  period_start: str
  period_end: str
  previous_period_id: str | None
  closing_entry_id: str | None
  is_closed: bool


async def fiscal_years(session: AsyncSession, company_id: UUID) -> list[FiscalYear]:
  """Every räkenskapsår of the company, oldest first."""
  rows = await session.scalars(select(FiscalPeriod).where(FiscalPeriod.company_id == company_id).order_by(FiscalPeriod.period_start))
  return [
    FiscalYear(
      id=str(row.id),
      name=row.name,
      period_start=row.period_start.isoformat(),
      period_end=row.period_end.isoformat(),
      previous_period_id=str(row.previous_period_id) if row.previous_period_id else None,
      closing_entry_id=str(row.closing_entry_id) if row.closing_entry_id else None,
      is_closed=row.is_closed is True,
    )
    for row in rows
  ]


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


async def employment_windows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The employees as api.salary.medelantal reads them."""
  rows = await session.scalars(select(Employee).where(Employee.company_id == company_id))
  return [column_values(row, ("employment_start", "employment_end", "employment_degree")) for row in rows]


def _db_values(model: type[ArsredovisningNarrative | AnnualReportProfile], values: Mapping[str, Any]) -> dict[str, Any]:
  """The values of a save as the columns take them: dates and times from their ISO text, None as SQL NULL also in a jsonb
  column, the amounts in a jsonb value as JSON numbers."""
  columns = model.__table__.c

  def value(name: str, given: Any) -> Any:
    kind = columns[name].type
    if given is None:
      return null()
    if isinstance(kind, JSONB):
      return to_js_value(given)
    if isinstance(given, str) and isinstance(kind, Date | DateTime):
      return date.fromisoformat(given) if isinstance(kind, Date) else datetime.fromisoformat(given)
    return given

  return {name: value(name, given) for name, given in values.items()}


async def _upsert_for_period[Row: ArsredovisningNarrative | AnnualReportProfile](session: AsyncSession, model: type[Row], values: Mapping[str, Any]) -> Row:
  """Create the fiscal period's one row, or write the given columns to it. In a savepoint: a refused save leaves the session
  usable."""
  statement = pg_insert(model).values(_db_values(model, values))
  statement = statement.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id"], set_={name: statement.excluded[name] for name in values})
  async with session.begin_nested():
    return (await session.scalars(statement.returning(model), execution_options={"populate_existing": True})).one()


async def narrative(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> ArsredovisningNarrative | None:
  # populate_existing: a merged save reads the row again after another save changed it.
  return await session.scalar(
    select(ArsredovisningNarrative).where(ArsredovisningNarrative.company_id == company_id, ArsredovisningNarrative.fiscal_period_id == fiscal_period_id),
    execution_options={"populate_existing": True},
  )


async def upsert_narrative(session: AsyncSession, values: Mapping[str, Any]) -> ArsredovisningNarrative:
  return await _upsert_for_period(session, ArsredovisningNarrative, values)


async def insert_narrative(session: AsyncSession, values: Mapping[str, Any]) -> ArsredovisningNarrative | None:
  """A plain insert: None when the period has a row already."""
  statement = pg_insert(ArsredovisningNarrative).values(_db_values(ArsredovisningNarrative, values))
  statement = statement.on_conflict_do_nothing(index_elements=["company_id", "fiscal_period_id"])
  async with session.begin_nested():
    return (await session.scalars(statement.returning(ArsredovisningNarrative), execution_options={"populate_existing": True})).one_or_none()


async def update_narrative_at(session: AsyncSession, values: Mapping[str, Any], updated_at: str) -> ArsredovisningNarrative | None:
  """Write to the period's row as it was last changed at `updated_at`: None when another save changed it since."""
  statement = (
    update(ArsredovisningNarrative)
    .where(
      ArsredovisningNarrative.company_id == values["company_id"],
      ArsredovisningNarrative.fiscal_period_id == values["fiscal_period_id"],
      ArsredovisningNarrative.updated_at == datetime.fromisoformat(updated_at),
    )
    .values(_db_values(ArsredovisningNarrative, values))
    .returning(ArsredovisningNarrative)
  )
  async with session.begin_nested():
    return (await session.scalars(statement, execution_options={"populate_existing": True, "synchronize_session": False})).one_or_none()


async def medelantal_override(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> int | None:
  return await session.scalar(
    select(ArsredovisningNarrative.medelantal_anstallda_override).where(
      ArsredovisningNarrative.company_id == company_id, ArsredovisningNarrative.fiscal_period_id == fiscal_period_id
    )
  )


async def profile(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> AnnualReportProfile | None:
  return await session.scalar(
    select(AnnualReportProfile).where(AnnualReportProfile.company_id == company_id, AnnualReportProfile.fiscal_period_id == fiscal_period_id)
  )


async def upsert_profile(session: AsyncSession, values: Mapping[str, Any]) -> AnnualReportProfile:
  return await _upsert_for_period(session, AnnualReportProfile, values)


async def version(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, version_id: UUID) -> AnnualReportVersion | None:
  return await session.scalar(
    select(AnnualReportVersion).where(
      AnnualReportVersion.id == version_id, AnnualReportVersion.company_id == company_id, AnnualReportVersion.fiscal_period_id == fiscal_period_id
    )
  )


async def signature_requests(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> list[ArsredovisningSignatureRequest]:
  """Every signer slot of the period, of its roster and its versions, oldest first."""
  rows = await session.scalars(
    select(ArsredovisningSignatureRequest)
    .where(ArsredovisningSignatureRequest.company_id == company_id, ArsredovisningSignatureRequest.fiscal_period_id == fiscal_period_id)
    .order_by(ArsredovisningSignatureRequest.created_at)
  )
  return list(rows)


async def insert_signature_request(session: AsyncSession, **values: Any) -> ArsredovisningSignatureRequest:
  request = ArsredovisningSignatureRequest(**values)
  async with session.begin_nested():
    session.add(request)
    await session.flush()
    await session.refresh(request)
  return request


async def sign_pending_request(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, request_id: UUID, version_id: UUID, **values: Any
) -> ArsredovisningSignatureRequest | None:
  """Write the signature to the slot while it is pending and bound to no other version: None when it is not."""
  slot = ArsredovisningSignatureRequest
  statement = (
    update(slot)
    .where(
      slot.id == request_id,
      slot.company_id == company_id,
      slot.fiscal_period_id == fiscal_period_id,
      slot.status == "pending",
      or_(slot.annual_report_version_id.is_(None), slot.annual_report_version_id == version_id),
    )
    .values(status="signed", annual_report_version_id=version_id, **values)
    .returning(slot)
  )
  async with session.begin_nested():
    return (await session.scalars(statement, execution_options={"populate_existing": True, "synchronize_session": False})).one_or_none()


async def version_signatures(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, version_id: UUID) -> list[ArsredovisningSignatureRequest]:
  """The signer slots bound to a version, oldest first."""
  rows = await session.scalars(
    select(ArsredovisningSignatureRequest)
    .where(
      ArsredovisningSignatureRequest.company_id == company_id,
      ArsredovisningSignatureRequest.fiscal_period_id == fiscal_period_id,
      ArsredovisningSignatureRequest.annual_report_version_id == version_id,
    )
    .order_by(ArsredovisningSignatureRequest.created_at)
  )
  return list(rows)


async def fixed_asset_note_rows(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The stored rows of the anläggningstillgångar note of every räkenskapsår with a narrative, by fiscal period."""
  rows = await session.execute(
    select(ArsredovisningNarrative.fiscal_period_id, ArsredovisningNarrative.fixed_asset_note_rows).where(ArsredovisningNarrative.company_id == company_id)
  )
  return {str(period_id): stated for period_id, stated in rows}


async def sie_imports_in_place(session: AsyncSession, company_id: UUID, fiscal_period_ids: Sequence[UUID]) -> list[SieImport]:
  rows = await session.scalars(
    select(SieImport)
    .where(SieImport.company_id == company_id, text(SIE_IMPORT_IN_PLACE_SQL), SieImport.fiscal_period_id.in_(fiscal_period_ids))
    .order_by(SieImport.id)
  )
  return list(rows)
