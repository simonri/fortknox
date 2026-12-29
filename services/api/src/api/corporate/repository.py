"""Corporate (Bolaget) queries."""

from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy import delete, exists, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.rows import pg_row, pg_value
from api.corporate.types import ShareClass, ShareEvent
from api.models.bookkeeping import FiscalPeriod
from api.models.corporate import BeneficialOwnerAssessment, ShareRegisterEvent
from api.models.parties import Party, PartyKind
from api.models.platform import ShareClass as ShareClassRow
from api.models.tax import Deadline
from api.models.tenancy import Company, CompanyRole, CompanyRoleRole, CompanySettings


async def has_share_register_events(session: AsyncSession, company_id: UUID) -> bool:
  return bool(await session.scalar(select(exists().where(ShareRegisterEvent.company_id == company_id))))


_SHARE_CLASS = tuple(getattr(ShareClassRow, name) for name in ShareClass.__annotations__)
_SHARE_EVENT = tuple(getattr(ShareRegisterEvent, name) for name in ShareEvent.__annotations__)


def _amounts_kept(mapping: Any) -> dict[str, Any]:
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


async def share_classes(session: AsyncSession, company_id: UUID) -> list[ShareClass]:
  statement = select(*_SHARE_CLASS).where(ShareClassRow.company_id == company_id).order_by(ShareClassRow.code)
  return [cast(ShareClass, _amounts_kept(row)) for row in (await session.execute(statement)).mappings()]


async def share_events(session: AsyncSession, company_id: UUID) -> list[ShareEvent]:
  """Every aktiebok entry, by number."""
  statement = select(*_SHARE_EVENT).where(ShareRegisterEvent.company_id == company_id).order_by(ShareRegisterEvent.event_number)
  return [cast(ShareEvent, _amounts_kept(row)) for row in (await session.execute(statement)).mappings()]


async def company_name(session: AsyncSession, company_id: UUID) -> str | None:
  return await session.scalar(select(Company.name).where(Company.id == company_id))


async def parties_in_company(session: AsyncSession, company_id: UUID, party_ids: Collection[str]) -> set[str]:
  """The party ids that belong to the company, of those given."""
  if not party_ids:
    return set()
  statement = select(Party.id).where(Party.company_id == company_id, Party.id.in_([UUID(id_) for id_ in party_ids]))
  return {str(party_id) for party_id in await session.scalars(statement)}


async def parties_with_org_number(session: AsyncSession, company_id: UUID, org_number: str) -> list[str]:
  """The company's (unmerged) parties with the org number, at most two."""
  statement = select(Party.id).where(Party.company_id == company_id, Party.merged_into.is_(None), Party.org_number == org_number).limit(2)
  return [str(party_id) for party_id in await session.scalars(statement)]


async def people_named(session: AsyncSession, company_id: UUID, name: str) -> list[str]:
  """The company's (unmerged) people with the name, case ignored, at most two. A "*" matches anything, as PostgREST's ilike read it."""
  statement = (
    select(Party.id)
    .where(
      Party.company_id == company_id,
      Party.merged_into.is_(None),
      Party.kind == PartyKind.PERSON,
      Party.display_name.ilike(escape_like_pattern(name).replace("*", "%")),
    )
    .limit(2)
  )
  return [str(party_id) for party_id in await session.scalars(statement)]


async def period_end_in_year(session: AsyncSession, company_id: UUID, year: int) -> date | None:
  """The last day of the räkenskapsår that ends in the year (the latest, of two)."""
  return await session.scalar(
    select(FiscalPeriod.period_end)
    .where(FiscalPeriod.company_id == company_id, FiscalPeriod.period_end >= date(year, 1, 1), FiscalPeriod.period_end <= date(year, 12, 31))
    .order_by(FiscalPeriod.period_end.desc())
    .limit(1)
  )


_DEADLINE = (Deadline.id, Deadline.source_key, Deadline.due_date, Deadline.title, Deadline.is_completed, Deadline.dismissed_at, Deadline.status)


async def deadline_by_source_key(session: AsyncSession, company_id: UUID, source_key: str) -> dict[str, Any] | None:
  statement = select(*_DEADLINE).where(Deadline.company_id == company_id, Deadline.source_key == source_key)
  row = (await session.execute(statement)).mappings().one_or_none()
  return pg_row(row) if row is not None else None


async def deadlines_with_prefix(session: AsyncSession, company_id: UUID, source_key_prefix: str) -> list[dict[str, Any]]:
  statement = select(*_DEADLINE).where(Deadline.company_id == company_id, Deadline.source_key.like(f"{source_key_prefix}%"))
  return [pg_row(row) for row in (await session.execute(statement)).mappings()]


async def delete_deadlines(session: AsyncSession, company_id: UUID, deadline_ids: Collection[str]) -> None:
  await session.execute(delete(Deadline).where(Deadline.company_id == company_id, Deadline.id.in_([UUID(id_) for id_ in deadline_ids])))


async def insert_deadline(session: AsyncSession, company_id: UUID, **values: Any) -> None:
  """A system reminder nobody has answered yet."""
  await session.execute(
    insert(Deadline).values(company_id=company_id, user_id=None, deadline_type="other", is_completed=False, source="system", is_auto_generated=True, **values)
  )


async def update_deadline(session: AsyncSession, company_id: UUID, deadline_id: str, values: dict[str, Any]) -> None:
  await session.execute(update(Deadline).where(Deadline.company_id == company_id, Deadline.id == UUID(deadline_id)).values(**values))


async def complete_deadlines(session: AsyncSession, company_id: UUID, source_key_prefix: str) -> None:
  now = datetime.now(UTC)
  await session.execute(
    update(Deadline)
    .where(Deadline.company_id == company_id, Deadline.source_key.like(f"{source_key_prefix}%"), Deadline.is_completed.is_(False))
    .values(is_completed=True, completed_at=now, status="confirmed", status_changed_at=now)
  )


async def completed_source_keys(session: AsyncSession, company_id: UUID, source_keys: Sequence[str]) -> set[str]:
  statement = select(Deadline.source_key).where(Deadline.company_id == company_id, Deadline.source_key.in_(source_keys), Deadline.is_completed.is_(True))
  return {key for key in await session.scalars(statement) if key is not None}


async def kontrolluppgifter_enabled(session: AsyncSession, company_id: UUID) -> bool:
  return bool(await session.scalar(select(CompanySettings.kontrolluppgifter_enabled).where(CompanySettings.company_id == company_id)))


async def beneficial_owner_roles(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  r = CompanyRole
  columns = (r.id, r.party_id, r.role, r.valid_from, r.valid_to, r.source, r.decision_id, r.registered_at, r.details, r.created_at)
  statement = select(*columns).where(r.company_id == company_id, r.role == CompanyRoleRole.VERKLIG_HUVUDMAN)
  return [pg_row(row) for row in (await session.execute(statement)).mappings()]


async def insert_beneficial_owner_role(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(CompanyRole).values(company_id=company_id, role=CompanyRoleRole.VERKLIG_HUVUDMAN, source="person", **values).returning(CompanyRole.id)
  return str((await session.execute(statement)).scalar_one())


async def end_role(session: AsyncSession, company_id: UUID, role_id: str, *, valid_to: date, details: dict[str, Any]) -> None:
  """Ends a role still open."""
  await session.execute(
    update(CompanyRole)
    .where(CompanyRole.company_id == company_id, CompanyRole.id == UUID(role_id), CompanyRole.valid_to.is_(None))
    .values(valid_to=valid_to, details=details)
  )


async def beneficial_owner_assessments(session: AsyncSession, company_id: UUID, limit: int) -> list[dict[str, Any]]:
  a = BeneficialOwnerAssessment
  columns = (
    a.id.label("beneficial_owner_assessment_id"),
    a.assessed_on,
    a.basis,
    a.conclusion,
    a.owners,
    a.family_aggregation_checked,
    a.family_note,
    a.control_agreements,
    a.control_note,
    a.changed,
    a.created_at,
  )
  statement = select(*columns).where(a.company_id == company_id).order_by(a.assessed_on.desc(), a.created_at.desc()).limit(limit)
  return [pg_row(row) for row in (await session.execute(statement)).mappings()]


async def insert_beneficial_owner_assessment(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(BeneficialOwnerAssessment).values(company_id=company_id, **values).returning(BeneficialOwnerAssessment.id)
  return str((await session.execute(statement)).scalar_one())
