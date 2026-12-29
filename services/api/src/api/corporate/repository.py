"""Corporate (Bolaget) queries."""

from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Uuid, delete, exists, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.rows import pg_row, pg_value
from api.common.invariants.uuid import is_uuid
from api.corporate.types import CompanyRole as CompanyRoleView
from api.corporate.types import ShareClass, ShareEvent, SignatoryRule
from api.models.bookkeeping import FiscalPeriod
from api.models.corporate import BeneficialOwnerAssessment, ShareRegisterEvent, ShareRegisterSetting
from api.models.parties import Party, PartyKind, PartyOrigin, PartyPersonPrivate
from api.models.platform import ShareClass as ShareClassRow
from api.models.tax import Deadline
from api.models.tenancy import Company, CompanyRole, CompanyRoleRole, CompanySettings, CompanySignatoryRule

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


async def insert_share_event(session: AsyncSession, company_id: UUID, **values: Any) -> dict[str, Any]:
  """Enters it, and has the database replay the whole register now rather than at commit, so a refusal is this entry's. Answers the
  number and the days the database gave it."""
  e = ShareRegisterEvent
  statement = insert(ShareRegisterEvent).values(company_id=company_id, **values).returning(e.id, e.event_number, e.event_date, e.occurred_on)
  entered = pg_row((await session.execute(statement)).mappings().one())
  await session.execute(text("SET CONSTRAINTS share_register_events_validate IMMEDIATE"))
  await session.execute(text("SET CONSTRAINTS share_register_events_validate DEFERRED"))
  return entered


async def insert_share_class(session: AsyncSession, company_id: UUID, **values: Any) -> ShareClass:
  statement = insert(ShareClassRow).values(company_id=company_id, **values).returning(*_SHARE_CLASS)
  return cast(ShareClass, _amounts_kept((await session.execute(statement)).mappings().one()))


async def update_share_class(session: AsyncSession, company_id: UUID, share_class_id: str, values: dict[str, Any]) -> ShareClass:
  statement = update(ShareClassRow).where(ShareClassRow.company_id == company_id, ShareClassRow.id == UUID(share_class_id)).values(**values)
  return cast(ShareClass, _amounts_kept((await session.execute(statement.returning(*_SHARE_CLASS))).mappings().one()))


async def register_settings(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  s = ShareRegisterSetting
  statement = select(s.is_avstamningsbolag, s.setup_completed_at).where(s.company_id == company_id)
  row = (await session.execute(statement)).mappings().one_or_none()
  return pg_row(row) if row is not None else None


async def save_register_settings(session: AsyncSession, company_id: UUID, **values: Any) -> str | None:
  """Writes the settings given and keeps the rest; answers when the setup was completed."""
  statement = pg_insert(ShareRegisterSetting).values(company_id=company_id, **values)
  statement = statement.on_conflict_do_update(index_elements=["company_id"], set_=values)
  completed_at = (await session.execute(statement.returning(ShareRegisterSetting.setup_completed_at))).scalar_one()
  return cast("str | None", pg_value(completed_at))


async def signed_in_member_is_no_admin(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the transaction has a session user who is neither the company's owner nor an administrator."""
  check = text("SELECT app.current_user_id() IS NOT NULL AND public.user_is_company_admin(:c) IS NOT TRUE")
  return bool(await session.scalar(check, {"c": company_id}))


@asynccontextmanager
async def as_service(session: AsyncSession) -> AsyncIterator[None]:
  """The block's writes in one savepoint and without a session user, as Accounted's service role made them: a viewer's request may be the
  one that makes them."""
  set_user = text("SELECT set_config('app.user_id', :u, true)")
  async with session.begin_nested():
    user = await session.scalar(text("SELECT current_setting('app.user_id', true)"))
    await session.execute(set_user, {"u": ""})
    yield
    await session.execute(set_user, {"u": user or ""})


async def company_name(session: AsyncSession, company_id: UUID) -> str | None:
  return await session.scalar(select(Company.name).where(Company.id == company_id))


def _uuids(ids: Iterable[str]) -> list[UUID]:
  """The ids that are uuids: any other names no row."""
  return [UUID(id_) for id_ in ids if is_uuid(id_)]


async def parties_in_company(session: AsyncSession, company_id: UUID, party_ids: Collection[str]) -> dict[str, dict[str, Any]]:
  """The parties that belong to the company, of those given, by id."""
  if not (wanted := _uuids(party_ids)):
    return {}
  statement = select(Party.id, Party.display_name, Party.kind, Party.org_number).where(Party.company_id == company_id, Party.id.in_(wanted))
  return {row["id"]: row for row in map(pg_row, (await session.execute(statement)).mappings())}


async def register_people(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every (unmerged) person of the Bolaget registers."""
  statement = (
    select(Party.id, Party.display_name)
    .where(Party.company_id == company_id, Party.kind == PartyKind.PERSON, Party.origin == PartyOrigin.BOLAGET, Party.merged_into.is_(None))
    .order_by(Party.id)
  )
  return [pg_row(row) for row in (await session.execute(statement)).mappings()]


async def ensure_register_party(session: AsyncSession, company_id: UUID, user_id: UUID, *, name: str, org_number: str | None, kind: str) -> str:
  """The company's party with the org number, or a new one of origin 'bolaget'."""
  ensured = func.public.ensure_party(company_id, user_id, name, org_number, kind, PartyOrigin.BOLAGET.value, type_=Uuid)
  return str((await session.execute(select(ensured))).scalar_one())


async def org_number_on_another_party(session: AsyncSession, company_id: UUID, org_number: str, party_id: str) -> bool:
  others = exists().where(Party.company_id == company_id, Party.org_number == org_number, Party.merged_into.is_(None), Party.id != UUID(party_id))
  return bool(await session.scalar(select(others)))


async def update_party(session: AsyncSession, company_id: UUID, party_id: str, values: dict[str, Any]) -> None:
  await session.execute(update(Party).where(Party.company_id == company_id, Party.id == UUID(party_id)).values(**values))


async def personnummer_on_another_party(session: AsyncSession, company_id: UUID, personnummer_hmac: str, party_id: str) -> bool:
  p = PartyPersonPrivate
  others = exists().where(p.company_id == company_id, p.personnummer_hmac == personnummer_hmac, p.party_id != UUID(party_id))
  return bool(await session.scalar(select(others)))


async def save_person_private(session: AsyncSession, company_id: UUID, party_id: str, values: dict[str, Any]) -> str | None:
  """Writes the particulars given and keeps the rest; answers the masked personnummer on file."""
  statement = pg_insert(PartyPersonPrivate).values(party_id=UUID(party_id), company_id=company_id, **values)
  statement = statement.on_conflict_do_update(index_elements=["party_id"], set_={"company_id": company_id, **values})
  return (await session.execute(statement.returning(PartyPersonPrivate.personnummer_masked))).scalar_one()


_PARTICULARS = (
  PartyPersonPrivate.party_id,
  PartyPersonPrivate.personnummer_masked,
  PartyPersonPrivate.foreign_id,
  PartyPersonPrivate.birth_date,
  PartyPersonPrivate.address_line1,
  PartyPersonPrivate.address_line2,
  PartyPersonPrivate.postal_code,
  PartyPersonPrivate.city,
  PartyPersonPrivate.country,
  PartyPersonPrivate.email,
)


async def person_particulars(session: AsyncSession, company_id: UUID, party_ids: Collection[str]) -> dict[str, dict[str, Any]]:
  """The particulars by party id, the personnummer masked only."""
  p = PartyPersonPrivate
  statement = select(*_PARTICULARS).where(p.company_id == company_id, p.party_id.in_(_uuids(party_ids)))
  return {row["party_id"]: row for row in map(pg_row, (await session.execute(statement)).mappings())}


async def identity_numbers(session: AsyncSession, company_id: UUID, party_ids: Collection[str]) -> list[tuple[str, bytes | None, str | None]]:
  """(party id, encrypted personnummer, foreign identity number) of the parties with particulars."""
  p = PartyPersonPrivate
  statement = select(p.party_id, p.personnummer_encrypted, p.foreign_id).where(p.company_id == company_id, p.party_id.in_(_uuids(party_ids)))
  return [(str(party_id), encrypted, foreign_id) for party_id, encrypted, foreign_id in await session.execute(statement)]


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


async def tic_snapshot(session: AsyncSession, company_id: UUID) -> Any:
  """The registry profile the company already has."""
  return await session.scalar(select(Company.tic_snapshot).where(Company.id == company_id))


async def has_roles(session: AsyncSession, company_id: UUID) -> bool:
  return bool(await session.scalar(select(exists().where(CompanyRole.company_id == company_id))))


async def has_signatory_rules(session: AsyncSession, company_id: UUID) -> bool:
  return bool(await session.scalar(select(exists().where(CompanySignatoryRule.company_id == company_id))))


async def claim_roles_seed(session: AsyncSession, company_id: UUID) -> bool:
  """Whether this call is the one that seeds the roles: given once per company."""
  await session.execute(pg_insert(ShareRegisterSetting).values(company_id=company_id).on_conflict_do_nothing(index_elements=["company_id"]))
  claim = (
    update(ShareRegisterSetting)
    .where(ShareRegisterSetting.company_id == company_id, ShareRegisterSetting.roles_seeded_at.is_(None))
    .values(roles_seeded_at=datetime.now(UTC))
    .returning(ShareRegisterSetting.company_id)
  )
  return await session.scalar(claim) is not None


_ROLE = tuple(getattr(CompanyRole, name) for name in CompanyRoleView.__annotations__)
_SIGNATORY_RULE = tuple(getattr(CompanySignatoryRule, name) for name in SignatoryRule.__annotations__)


async def company_roles(session: AsyncSession, company_id: UUID) -> list[CompanyRoleView]:
  """Every role, ended ones included, by start (an unknown start first)."""
  r = CompanyRole
  statement = select(*_ROLE).where(r.company_id == company_id).order_by(r.valid_from.asc().nulls_first(), r.created_at)
  return [cast(CompanyRoleView, pg_row(row)) for row in (await session.execute(statement)).mappings()]


async def company_role(session: AsyncSession, company_id: UUID, role_id: str) -> CompanyRoleView | None:
  if not is_uuid(role_id):
    return None
  statement = select(*_ROLE).where(CompanyRole.company_id == company_id, CompanyRole.id == UUID(role_id))
  row = (await session.execute(statement)).mappings().one_or_none()
  return cast(CompanyRoleView, pg_row(row)) if row is not None else None


async def insert_company_role(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  """Stamped by the clock, not the transaction: roles added in one request keep their order."""
  statement = insert(CompanyRole).values(company_id=company_id, created_at=func.clock_timestamp(), **values).returning(CompanyRole.id)
  return str((await session.execute(statement)).scalar_one())


async def signatory_rules(session: AsyncSession, company_id: UUID) -> list[SignatoryRule]:
  """Every firmateckning, ended ones included, by start (an unknown start first)."""
  r = CompanySignatoryRule
  statement = select(*_SIGNATORY_RULE).where(r.company_id == company_id).order_by(r.valid_from.asc().nulls_first(), r.created_at)
  return [cast(SignatoryRule, pg_row(row)) for row in (await session.execute(statement)).mappings()]


async def insert_signatory_rule(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  """Stamped by the clock, not the transaction: rules added in one request keep their order."""
  r = CompanySignatoryRule
  statement = insert(CompanySignatoryRule).values(company_id=company_id, created_at=func.clock_timestamp(), **values).returning(r.id)
  return str((await session.execute(statement)).scalar_one())


async def end_open_signatory_rules(session: AsyncSession, company_id: UUID, rule_ids: Collection[str], valid_to: date) -> None:
  r = CompanySignatoryRule
  await session.execute(
    update(CompanySignatoryRule).where(r.company_id == company_id, r.id.in_(_uuids(rule_ids)), r.valid_to.is_(None)).values(valid_to=valid_to)
  )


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
