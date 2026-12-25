"""Annual report queries."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Date, DateTime, delete, func, null, or_, select, text, update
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
from api.models.closing import AnnualReportProfile, AnnualReportVersion, ArsredovisningNarrative, ArsredovisningSignatureRequest, ArsredovisningSubmission
from api.models.corporate import SigningRequest, SigningRequestSigner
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


async def period_exists(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> bool:
  return await session.scalar(select(FiscalPeriod.id).where(FiscalPeriod.id == fiscal_period_id, FiscalPeriod.company_id == company_id)) is not None


async def has_registered_submission(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> bool:
  submission = ArsredovisningSubmission
  found = await session.scalar(
    select(submission.id)
    .where(submission.company_id == company_id, submission.fiscal_period_id == fiscal_period_id, submission.status == "registrerad")
    .limit(1)
  )
  return found is not None


async def clear_narrative_confirmation(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  await session.execute(
    update(AnnualReportProfile)
    .where(AnnualReportProfile.company_id == company_id, AnnualReportProfile.fiscal_period_id == fiscal_period_id)
    .values(narrative_confirmed_at=None)
  )


async def signer_roster_confirmed_at(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> datetime | None:
  return await session.scalar(
    select(AnnualReportProfile.signer_roster_confirmed_at).where(
      AnnualReportProfile.company_id == company_id, AnnualReportProfile.fiscal_period_id == fiscal_period_id
    )
  )


async def lock_versions(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  """One version of a period is created at a time, until the transaction ends."""
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"{company_id}:{fiscal_period_id}"})


async def versions(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> list[AnnualReportVersion]:
  """Every version of the period, newest first."""
  rows = await session.scalars(
    select(AnnualReportVersion)
    .where(AnnualReportVersion.company_id == company_id, AnnualReportVersion.fiscal_period_id == fiscal_period_id)
    .order_by(AnnualReportVersion.version_number.desc()),
    execution_options={"populate_existing": True},
  )
  return list(rows)


async def version_with_content(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, content_hash: str) -> AnnualReportVersion | None:
  return await session.scalar(
    select(AnnualReportVersion).where(
      AnnualReportVersion.company_id == company_id,
      AnnualReportVersion.fiscal_period_id == fiscal_period_id,
      AnnualReportVersion.content_hash == content_hash,
    ),
    execution_options={"populate_existing": True},
  )


async def latest_version(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> tuple[int, UUID] | None:
  """The number and id of the period's newest version."""
  row = (
    await session.execute(
      select(AnnualReportVersion.version_number, AnnualReportVersion.id)
      .where(AnnualReportVersion.company_id == company_id, AnnualReportVersion.fiscal_period_id == fiscal_period_id)
      .order_by(AnnualReportVersion.version_number.desc())
      .limit(1)
    )
  ).first()
  return row._tuple() if row else None


async def insert_version(session: AsyncSession, *, ixbrl_data: Any, **values: Any) -> AnnualReportVersion:
  statement = pg_insert(AnnualReportVersion).values(**values, ixbrl_data=null() if ixbrl_data is None else ixbrl_data).returning(AnnualReportVersion)
  return (await session.scalars(statement)).one()


async def finalize_version(session: AsyncSession, version: AnnualReportVersion, user_id: UUID) -> AnnualReportVersion:
  """Lock a draft for signing; the version it replaces can then no longer be signed or filed."""
  finalized = (
    await session.scalars(
      update(AnnualReportVersion)
      .where(AnnualReportVersion.id == version.id, AnnualReportVersion.company_id == version.company_id)
      .values(status="ready_for_signature", finalized_at=func.now(), finalized_by=user_id)
      .returning(AnnualReportVersion),
      execution_options={"populate_existing": True, "synchronize_session": False},
    )
  ).one()
  await session.execute(
    update(AnnualReportVersion)
    .where(
      AnnualReportVersion.id == version.supersedes_version_id,
      AnnualReportVersion.company_id == version.company_id,
      AnnualReportVersion.status.in_(("ready_for_signature", "signed")),
    )
    .values(status="superseded"),
    execution_options={"synchronize_session": False},
  )
  return finalized


async def bind_roster(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, version_id: UUID) -> int:
  """Bind the pending roster to a version. The number of slots bound."""
  slot = ArsredovisningSignatureRequest
  bound = await session.scalars(
    update(slot)
    .where(slot.company_id == company_id, slot.fiscal_period_id == fiscal_period_id, slot.status == "pending", slot.annual_report_version_id.is_(None))
    .values(annual_report_version_id=version_id)
    .returning(slot.id),
    execution_options={"synchronize_session": False},
  )
  return len(bound.all())


async def copy_latest_roster(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, version_id: UUID) -> None:
  """Give a version pending slots for the signers of the newest other version that has any, each role and name once."""
  await session.execute(
    text("""
      INSERT INTO arsredovisning_signature_requests
        (user_id, company_id, fiscal_period_id, annual_report_version_id, role, signer_name, status)
      SELECT CAST(:user AS uuid), CAST(:company AS uuid), CAST(:period AS uuid), CAST(:version AS uuid), roster.role, roster.signer_name, 'pending'
      FROM (
        SELECT DISTINCT ON (lower(trim(request.role)), lower(trim(request.signer_name))) request.role, request.signer_name
        FROM arsredovisning_signature_requests request
        JOIN annual_report_versions prior_version ON prior_version.id = request.annual_report_version_id
        WHERE prior_version.company_id = :company
          AND prior_version.fiscal_period_id = :period
          AND prior_version.id <> :version
          AND prior_version.version_number = (
            SELECT max(candidate.version_number)
            FROM annual_report_versions candidate
            WHERE candidate.company_id = :company
              AND candidate.fiscal_period_id = :period
              AND candidate.id <> :version
              AND EXISTS (SELECT 1 FROM arsredovisning_signature_requests slot WHERE slot.annual_report_version_id = candidate.id)
          )
        ORDER BY lower(trim(request.role)), lower(trim(request.signer_name)), request.created_at DESC
      ) AS roster
    """),
    {"user": user_id, "company": company_id, "period": fiscal_period_id, "version": version_id},
  )


async def signature_request(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, request_id: UUID) -> ArsredovisningSignatureRequest | None:
  """A signer slot while it is pending."""
  slot = ArsredovisningSignatureRequest
  return await session.scalar(
    select(slot).where(slot.id == request_id, slot.company_id == company_id, slot.fiscal_period_id == fiscal_period_id, slot.status == "pending"),
    execution_options={"populate_existing": True},
  )


async def is_on_roster(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, role: str, signer_name: str) -> bool:
  """Whether the pending roster has a slot for the role and name, in any case."""
  slot = ArsredovisningSignatureRequest
  found = await session.scalar(
    select(slot.id)
    .where(
      slot.company_id == company_id,
      slot.fiscal_period_id == fiscal_period_id,
      slot.status == "pending",
      slot.annual_report_version_id.is_(None),
      slot.role.ilike(role),
      slot.signer_name.ilike(signer_name),
    )
    .limit(1)
  )
  return found is not None


async def has_bankid_signature(session: AsyncSession, company_id: UUID, version_id: UUID) -> bool:
  slot = ArsredovisningSignatureRequest
  found = await session.scalar(
    select(slot.id)
    .where(slot.company_id == company_id, slot.annual_report_version_id == version_id, slot.status == "signed", slot.signing_method == "bankid")
    .limit(1)
  )
  return found is not None


async def decline_pending_request(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, request_id: UUID) -> ArsredovisningSignatureRequest | None:
  """None when the slot is not pending."""
  slot = ArsredovisningSignatureRequest
  statement = (
    update(slot)
    .where(slot.id == request_id, slot.company_id == company_id, slot.fiscal_period_id == fiscal_period_id, slot.status == "pending")
    .values(status="declined")
    .returning(slot)
  )
  async with session.begin_nested():
    return (await session.scalars(statement, execution_options={"populate_existing": True, "synchronize_session": False})).one_or_none()


async def delete_roster_request(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, request_id: UUID) -> bool:
  """Remove a pending slot no version has bound: False when there is no such slot."""
  slot = ArsredovisningSignatureRequest
  statement = (
    delete(slot)
    .where(
      slot.id == request_id,
      slot.company_id == company_id,
      slot.fiscal_period_id == fiscal_period_id,
      slot.status == "pending",
      slot.annual_report_version_id.is_(None),
    )
    .returning(slot.id)
  )
  async with session.begin_nested():
    return (await session.scalars(statement, execution_options={"synchronize_session": False})).one_or_none() is not None


async def bankid_signer_statuses(session: AsyncSession, company_id: UUID, request_id: UUID) -> list[tuple[str, str]]:
  """The status of each BankID signer of a slot, with the status of the signing request it belongs to."""
  rows = await session.execute(
    select(SigningRequestSigner.status, SigningRequest.status)
    .join(SigningRequest, SigningRequest.id == SigningRequestSigner.signing_request_id)
    .where(SigningRequestSigner.company_id == company_id, SigningRequestSigner.annual_report_signature_id == request_id)
  )
  return [(signer, request) for signer, request in rows]


async def cancel_signing_of_superseded_versions(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> None:
  superseded = select(AnnualReportVersion.id).where(
    AnnualReportVersion.company_id == company_id, AnnualReportVersion.fiscal_period_id == fiscal_period_id, AnnualReportVersion.status == "superseded"
  )
  statement = (
    update(SigningRequest)
    .where(SigningRequest.company_id == company_id, SigningRequest.annual_report_version_id.in_(superseded), SigningRequest.status == "open")
    .values(status="cancelled", cancelled_at=datetime.now(UTC))
  )
  async with session.begin_nested():
    await session.execute(statement, execution_options={"synchronize_session": False})
