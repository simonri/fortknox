"""Meetings' queries. Ids and dates are text, as the services compare them; amounts are Decimal."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict, cast
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.common.invariants.uuid import is_uuid
from api.corporate.capital.values import date_or_none, uuid_or_none
from api.corporate.meetings.types import DECISION_COLUMNS, MEETING_COLUMNS, DecisionRecord, MeetingRecord
from api.models.bookkeeping import FiscalPeriod
from api.models.closing import AnnualReportVersion, ArsredovisningNarrative
from api.models.corporate import SigningRequest, SigningRequestSigner
from api.models.platform import CorporateDecision, CorporateMeeting

_MEETING = tuple(getattr(CorporateMeeting, name) for name in MEETING_COLUMNS.split(", "))
_DECISION = tuple((CorporateDecision.text_.label("text") if name == "text" else getattr(CorporateDecision, name)) for name in DECISION_COLUMNS.split(", "))
_DATES = frozenset({"meeting_date", "kallelse_date"})
_IDS = frozenset({"chair_party_id", "secretary_party_id", "fiscal_period_id", "minutes_document_id", "signed_document_id", "signing_request_id"})


def _record(mapping: Any) -> dict[str, Any]:
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


def _json(value: Any) -> Any:
  """What a jsonb column stores: an amount as the JSON number Accounted wrote, 1000 rather than 1000.0."""
  if isinstance(value, dict):
    return {key: _json(item) for key, item in value.items()}
  if isinstance(value, list | tuple):
    return [_json(item) for item in value]
  if isinstance(value, Decimal | float):
    return int(value) if value == int(value) else float(value)
  return value


def _meeting_values(values: Mapping[str, Any]) -> dict[str, Any]:
  out = dict(values)
  for key in out.keys() & _DATES:
    out[key] = date_or_none(out[key])
  for key in out.keys() & _IDS:
    out[key] = uuid_or_none(out[key])
  if "adjuster_party_ids" in out:
    out["adjuster_party_ids"] = [UUID(party_id) for party_id in out["adjuster_party_ids"]]
  return {**out, **{key: _json(out[key]) for key in ("voting_list", "attendees") if key in out}}


async def meeting(session: AsyncSession, company_id: UUID, meeting_id: str) -> MeetingRecord | None:
  """None when it is not the company's, or the id is none."""
  if not is_uuid(meeting_id):
    return None
  statement = select(*_MEETING).where(CorporateMeeting.company_id == company_id, CorporateMeeting.id == UUID(meeting_id))
  row = (await session.execute(statement)).mappings().one_or_none()
  return cast(MeetingRecord, _record(row)) if row is not None else None


async def meetings(session: AsyncSession, company_id: UUID, *, kind: str | None = None, fiscal_period_id: str | None = None) -> list[MeetingRecord]:
  """Newest first."""
  statement = select(*_MEETING).where(CorporateMeeting.company_id == company_id)
  if kind:
    statement = statement.where(CorporateMeeting.kind == kind)
  if fiscal_period_id:
    statement = statement.where(CorporateMeeting.fiscal_period_id == UUID(fiscal_period_id))
  statement = statement.order_by(CorporateMeeting.meeting_date.desc(), CorporateMeeting.created_at.desc()).limit(500)
  return [cast(MeetingRecord, _record(row)) for row in (await session.execute(statement)).mappings()]


async def insert_meeting(session: AsyncSession, company_id: UUID, **values: Any) -> str:
  statement = insert(CorporateMeeting).values(company_id=company_id, **_meeting_values(values)).returning(CorporateMeeting.id)
  return str((await session.execute(statement)).scalar_one())


async def update_meeting(
  session: AsyncSession, company_id: UUID, meeting_id: str, *, while_status: str | None = None, unless_signing: bool = False, **values: Any
) -> dict[str, Any] | None:
  """The meeting's {id, sequence_number} after the update, None when no row moved: with `while_status`, only while it still has that
  status; with `unless_signing`, only while no signing request holds it."""
  m = CorporateMeeting
  statement = update(m).where(m.company_id == company_id, m.id == UUID(meeting_id))
  if while_status is not None:
    statement = statement.where(m.status == while_status)
  if unless_signing:
    statement = statement.where(m.signing_request_id.is_(None))
  row = (await session.execute(statement.values(**_meeting_values(values)).returning(m.id, m.sequence_number))).mappings().one_or_none()
  return _record(row) if row is not None else None


async def fill_signed_document(session: AsyncSession, company_id: UUID, meeting_id: str, document_id: str) -> None:
  """The sealed copy of minutes already signed, when it has none."""
  m = CorporateMeeting
  statement = update(m).where(m.company_id == company_id, m.id == UUID(meeting_id), m.signed_document_id.is_(None))
  await session.execute(statement.values(signed_document_id=UUID(document_id)))


async def delete_draft_meeting(session: AsyncSession, company_id: UUID, meeting_id: str) -> bool:
  """Whether a draft was deleted, its decisions with it."""
  m = CorporateMeeting
  statement = delete(m).where(m.company_id == company_id, m.id == UUID(meeting_id), m.status == "draft").returning(m.id)
  return (await session.scalar(statement)) is not None


async def last_board_number(session: AsyncSession, company_id: UUID) -> int:
  """The number of the company's latest numbered board minutes, 0 before the first."""
  m = CorporateMeeting
  return await session.scalar(select(func.max(m.sequence_number)).where(m.company_id == company_id, m.organ == "styrelse")) or 0


async def decisions(session: AsyncSession, company_id: UUID, meeting_id: str) -> list[DecisionRecord]:
  """The paragraphs of a meeting, in order."""
  d = CorporateDecision
  statement = select(*_DECISION).where(d.company_id == company_id, d.meeting_id == UUID(meeting_id)).order_by(d.item_number, d.created_at)
  return [cast(DecisionRecord, _record(row)) for row in (await session.execute(statement)).mappings()]


async def decision(session: AsyncSession, company_id: UUID, decision_id: str) -> DecisionRecord | None:
  if not is_uuid(decision_id):
    return None
  d = CorporateDecision
  row = (await session.execute(select(*_DECISION).where(d.company_id == company_id, d.id == UUID(decision_id)))).mappings().one_or_none()
  return cast(DecisionRecord, _record(row)) if row is not None else None


def _decision_values(values: Mapping[str, Any]) -> dict[str, Any]:
  return {"text_" if key == "text" else key: _json(value) if key == "payload" else value for key, value in values.items()}


async def insert_decision(session: AsyncSession, company_id: UUID, meeting_id: str, **values: Any) -> str:
  statement = insert(CorporateDecision).values(company_id=company_id, meeting_id=UUID(meeting_id), **_decision_values(values)).returning(CorporateDecision.id)
  return str((await session.execute(statement)).scalar_one())


async def update_decision(session: AsyncSession, company_id: UUID, decision_id: str, **values: Any) -> None:
  d = CorporateDecision
  await session.execute(update(d).where(d.company_id == company_id, d.id == UUID(decision_id)).values(**_decision_values(values)))


async def delete_decision(session: AsyncSession, company_id: UUID, decision_id: str) -> None:
  await session.execute(delete(CorporateDecision).where(CorporateDecision.company_id == company_id, CorporateDecision.id == UUID(decision_id)))


class MeetingFiscalPeriod(TypedDict):
  id: str
  period_start: str
  period_end: str


async def fiscal_period(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> MeetingFiscalPeriod | None:
  """The fiscal year of the company, None when it is not the company's."""
  p = FiscalPeriod
  statement = select(p.id, p.period_start, p.period_end).where(p.company_id == company_id, p.id == UUID(fiscal_period_id))
  row = (await session.execute(statement)).mappings().one_or_none()
  return cast(MeetingFiscalPeriod, _record(row)) if row is not None else None


async def save_agm(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, *, agm_date: str, disposition_outcome: str | None, disposition: str | None
) -> None:
  """The årsstämma's fields on the year's årsredovisning narrative; the rest of the narrative stands."""
  values = {
    "user_id": user_id,
    "agm_date": date.fromisoformat(agm_date),
    "agm_disposition_outcome": disposition_outcome,
    "agm_disposition_decision": disposition,
  }
  statement = pg_insert(ArsredovisningNarrative).values(company_id=company_id, fiscal_period_id=UUID(fiscal_period_id), **values)
  await session.execute(statement.on_conflict_do_update(index_elements=["company_id", "fiscal_period_id"], set_=values))


async def signing_request(session: AsyncSession, company_id: UUID, request_id: str) -> Any:
  """(status, expires_at, completed_at, signed_document_id) of a signing request, the times as datetimes."""
  r = SigningRequest
  statement = select(r.status, r.expires_at, r.completed_at, r.signed_document_id).where(r.company_id == company_id, r.id == UUID(request_id))
  return (await session.execute(statement)).one_or_none()


async def signer_names(session: AsyncSession, company_id: UUID, request_id: str) -> list[tuple[str, str | None, str | None]]:
  """(name, bankid_given_name, bankid_surname) of a request's signers, in order."""
  s = SigningRequestSigner
  statement = (
    select(s.name, s.bankid_given_name, s.bankid_surname).where(s.company_id == company_id, s.signing_request_id == UUID(request_id)).order_by(s.position)
  )
  return [(row.name, row.bankid_given_name, row.bankid_surname) for row in await session.execute(statement)]


async def signer_states(session: AsyncSession, company_id: UUID, request_id: str) -> list[dict[str, Any]]:
  """{name, role_label, status, signed_at} of a request's signers, in order."""
  s = SigningRequestSigner
  statement = (
    select(s.name, s.role_label, s.status, s.signed_at).where(s.company_id == company_id, s.signing_request_id == UUID(request_id)).order_by(s.position)
  )
  return [_record(row) for row in (await session.execute(statement)).mappings()]


async def latest_annual_report(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[str, dict[str, Any] | None] | None:
  """(id, report_data) of the year's latest årsredovisning version that is not superseded."""
  version = AnnualReportVersion
  statement = (
    select(version.id, version.report_data)
    .where(version.company_id == company_id, version.fiscal_period_id == UUID(fiscal_period_id), version.status != "superseded")
    .order_by(version.version_number.desc())
    .limit(1)
  )
  row = (await session.execute(statement)).one_or_none()
  return (str(row.id), row.report_data) if row is not None else None


async def narrative_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[str | None, Decimal | None] | None:
  """(resultatdisposition, proposed_dividend) of the year's narrative."""
  narrative = ArsredovisningNarrative
  statement = select(narrative.resultatdisposition, narrative.proposed_dividend).where(
    narrative.company_id == company_id, narrative.fiscal_period_id == UUID(fiscal_period_id)
  )
  row = (await session.execute(statement)).one_or_none()
  return (row.resultatdisposition, row.proposed_dividend) if row is not None else None
