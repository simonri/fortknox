"""The queries of Avtal och åtaganden: the agreements with their expected payments, the securities and the group links."""

from collections.abc import Collection, Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import exists, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.common.invariants.uuid import is_uuid
from api.corporate.capital.values import date_or_none, uuid_or_none
from api.models.arkiv import Agreement, AgreementObligation, AgreementOrigin, AgreementStatus
from api.models.documents import DocumentAttachment
from api.models.parties import Party
from api.models.platform import SecuritiesAndContingency
from api.models.tax import Deadline
from api.models.tenancy import Company, CompanyGroupLink

AGREEMENT_COLUMNS = (
  "kind",
  "title",
  "counterparty_name",
  "counterparty_party_id",
  "starts_on",
  "ends_on",
  "notice_months",
  "renewal_terms",
  "amount",
  "currency",
  "period",
  "first_due_on",
  "principal",
  "interest_rate",
  "document_id",
  "notes",
)
"""What a person writes of an agreement."""
SECURITY_COLUMNS = (
  "kind",
  "description",
  "amount",
  "in_favour_of_name",
  "in_favour_of_party_id",
  "for_group_company",
  "agreement_id",
  "valid_from",
  "valid_to",
  "document_id",
  "notes",
)
GROUP_LINK_COLUMNS = (
  "relation",
  "counterparty_name",
  "counterparty_org_number",
  "counterparty_registered_office",
  "party_id",
  "ownership_percent",
  "voting_percent",
  "valid_from",
  "valid_to",
  "bas_account",
  "linked_company_id",
  "notes",
)
_DATES = frozenset({"starts_on", "ends_on", "first_due_on", "valid_from", "valid_to"})

_AGREEMENT = tuple(getattr(Agreement, name) for name in ("id", "company_id", "origin", "status", "source_document_id", *AGREEMENT_COLUMNS))
_SECURITY = tuple(getattr(SecuritiesAndContingency, name) for name in ("id", *SECURITY_COLUMNS))
_GROUP_LINK = tuple(getattr(CompanyGroupLink, name) for name in ("id", *GROUP_LINK_COLUMNS))

type Row = dict[str, Any]


def _row(mapping: Any) -> Row:
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


def _values(columns: Mapping[str, Any]) -> Row:
  return {key: date_or_none(value) if key in _DATES else uuid_or_none(value) if key.endswith("_id") else value for key, value in columns.items()}


async def _rows(session: AsyncSession, statement: Any) -> list[Row]:
  return [_row(row) for row in (await session.execute(statement)).mappings()]


async def _one_or_none(session: AsyncSession, statement: Any) -> Row | None:
  row = (await session.execute(statement)).mappings().one_or_none()
  return None if row is None else _row(row)


async def _written(session: AsyncSession, statement: Any) -> Row:
  return _row((await session.execute(statement)).mappings().one())


async def agreements(session: AsyncSession, company_id: UUID, *, status: str | None = None, kind: str | None = None, origin: str | None = None) -> list[Row]:
  statement = select(*_AGREEMENT).where(Agreement.company_id == company_id)
  for column, wanted in ((Agreement.status, status), (Agreement.kind, kind), (Agreement.origin, origin)):
    if wanted:
      statement = statement.where(column == wanted)
  return await _rows(session, statement.order_by(Agreement.status, Agreement.title, Agreement.id))


async def agreement(session: AsyncSession, company_id: UUID, agreement_id: str) -> Row | None:
  if not is_uuid(agreement_id):
    return None
  return await _one_or_none(session, select(*_AGREEMENT).where(Agreement.company_id == company_id, Agreement.id == UUID(agreement_id)))


async def agreement_titles(session: AsyncSession, company_id: UUID, agreement_ids: Collection[str]) -> dict[str, str]:
  statement = select(Agreement.id, Agreement.title).where(Agreement.company_id == company_id, Agreement.id.in_([UUID(id_) for id_ in agreement_ids]))
  return {str(id_): title for id_, title in await session.execute(statement)}


async def insert_manual_agreement(session: AsyncSession, company_id: UUID, created_by: UUID, columns: Mapping[str, Any]) -> Row:
  written = {"origin": AgreementOrigin.MANUAL, "status": AgreementStatus.ACTIVE, "created_by": created_by, "source_document_id": None, **_values(columns)}
  return await _written(session, insert(Agreement).values(company_id=company_id, **written).returning(*_AGREEMENT))


async def update_manual_agreement(session: AsyncSession, company_id: UUID, agreement_id: str, columns: Mapping[str, Any]) -> Row:
  own = (Agreement.company_id == company_id, Agreement.id == UUID(agreement_id), Agreement.origin == AgreementOrigin.MANUAL)
  return await _written(session, update(Agreement).where(*own).values(**_values(columns)).returning(*_AGREEMENT))


async def obligations(session: AsyncSession, company_id: UUID, *, since: str, agreement_id: str | None = None) -> list[Row]:
  """The expected payments due from a day on, oldest first."""
  o = AgreementObligation
  statement = select(o.id, o.agreement_id, o.kind, o.due_on, o.amount, o.currency, o.direction, o.status, o.amount_is_estimate, o.transaction_id).where(
    o.company_id == company_id, o.due_on >= date.fromisoformat(since)
  )
  if agreement_id:
    statement = statement.where(o.agreement_id == UUID(agreement_id))
  return await _rows(session, statement.order_by(o.due_on, o.id))


async def agreement_deadlines(session: AsyncSession, company_id: UUID) -> dict[str, Row]:
  """The agreements' open dates in Viktiga datum, by source key."""
  d = Deadline
  open_ = (d.company_id == company_id, d.source_key.like("agreement:%"), d.is_completed.is_(False), d.dismissed_at.is_(None))
  return {row["source_key"]: row for row in await _rows(session, select(d.source_key, d.due_date, d.title).where(*open_))}


async def party_exists(session: AsyncSession, company_id: UUID, party_id: str) -> bool:
  return bool(await session.scalar(select(exists().where(Party.company_id == company_id, Party.id == UUID(party_id)))))


async def document_exists(session: AsyncSession, company_id: UUID, document_id: str) -> bool:
  d = DocumentAttachment
  return bool(await session.scalar(select(exists().where(d.company_id == company_id, d.id == UUID(document_id)))))


async def securities(session: AsyncSession, company_id: UUID) -> list[Row]:
  s = SecuritiesAndContingency
  return await _rows(session, select(*_SECURITY).where(s.company_id == company_id).order_by(s.kind, s.valid_from.asc().nulls_first(), s.id))


async def security(session: AsyncSession, company_id: UUID, security_id: str) -> Row | None:
  if not is_uuid(security_id):
    return None
  s = SecuritiesAndContingency
  return await _one_or_none(session, select(*_SECURITY).where(s.company_id == company_id, s.id == UUID(security_id)))


async def insert_security(session: AsyncSession, company_id: UUID, user_id: UUID, columns: Mapping[str, Any]) -> Row:
  statement = insert(SecuritiesAndContingency).values(company_id=company_id, user_id=user_id, **_values(columns))
  return await _written(session, statement.returning(*_SECURITY))


async def update_security(session: AsyncSession, company_id: UUID, security_id: str, columns: Mapping[str, Any]) -> Row:
  s = SecuritiesAndContingency
  statement = update(s).where(s.company_id == company_id, s.id == UUID(security_id)).values(**_values(columns))
  return await _written(session, statement.returning(*_SECURITY))


async def group_links(session: AsyncSession, company_id: UUID) -> list[Row]:
  g = CompanyGroupLink
  return await _rows(session, select(*_GROUP_LINK).where(g.company_id == company_id).order_by(g.relation, g.counterparty_name, g.id))


async def group_link(session: AsyncSession, company_id: UUID, group_link_id: str) -> Row | None:
  if not is_uuid(group_link_id):
    return None
  g = CompanyGroupLink
  return await _one_or_none(session, select(*_GROUP_LINK).where(g.company_id == company_id, g.id == UUID(group_link_id)))


async def insert_group_link(session: AsyncSession, company_id: UUID, user_id: UUID, columns: Mapping[str, Any]) -> Row:
  statement = insert(CompanyGroupLink).values(company_id=company_id, user_id=user_id, **_values(columns))
  return await _written(session, statement.returning(*_GROUP_LINK))


async def update_group_link(session: AsyncSession, company_id: UUID, group_link_id: str, columns: Mapping[str, Any]) -> Row:
  g = CompanyGroupLink
  statement = update(g).where(g.company_id == company_id, g.id == UUID(group_link_id)).values(**_values(columns))
  return await _written(session, statement.returning(*_GROUP_LINK))


async def entity_type(session: AsyncSession, company_id: UUID) -> str | None:
  return await session.scalar(select(Company.entity_type).where(Company.id == company_id))


async def shares_a_team(session: AsyncSession, company_id: UUID, other_company_id: str) -> bool:
  """Whether two companies are in the same team. A signed-in user's other company must be one they are a member of, as Accounted's
  row-level security had it."""
  statement = text("""
    SELECT EXISTS (
      SELECT 1 FROM companies own JOIN companies other ON other.team_id = own.team_id
      WHERE own.id = :own AND other.id = :other
        AND (app.current_user_id() IS NULL OR other.id IN (SELECT public.user_company_ids()))
    )
  """)
  return bool(await session.scalar(statement, {"own": company_id, "other": UUID(other_company_id)}))
