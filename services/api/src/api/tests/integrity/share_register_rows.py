"""Rows for the aktiebok pg tests (test_pg_bolaget_registers, test_pg_share_register_setup): the inserts Accounted's
tests/pg/{bolaget-registers,share-register-setup}.pg.test.ts make.

An entry runs the deferred replay check at once (commit_checks), where Accounted's autocommitted insert met it at COMMIT."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.tests.fixtures.pg import Seeded, commit_checks, insert_company_member, insert_user, refused, scalar
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

NOTE = "INSERT INTO share_register_events (company_id, event_date, kind, note) VALUES (:c, '2021-01-01', 'anteckning', 'x') RETURNING id"


async def refuses(session: AsyncSession, sql: str, match: str | None = None, *, sqlstate: str | None = None, **params: Any) -> None:
  async with refused(session, match) as refusal:
    await session.execute(text(sql), params)
  if sqlstate:
    assert refusal.sqlstate == sqlstate


async def member_of(session: AsyncSession, company: Seeded, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, company.company_id, user_id, role)
  return user_id


def operation(session: AsyncSession, company: Seeded, user_id: UUID) -> OperationContext:
  return OperationContext(session=session, company_id=company.company_id, user_id=user_id, log=structlog.get_logger())


async def party(session: AsyncSession, company: Seeded, name: str, kind: str = "person", origin: str = "bolaget") -> UUID:
  return await scalar(
    session,
    "INSERT INTO parties (company_id, user_id, display_name, kind, origin) VALUES (:c, :u, :n, :k, :o) RETURNING id",
    c=company.company_id,
    u=company.user_id,
    n=name,
    k=kind,
    o=origin,
  )


async def share_class(session: AsyncSession, company: Seeded, code: str = "A", votes: int = 1) -> UUID:
  return await scalar(
    session,
    "INSERT INTO share_classes (company_id, code, votes_per_share) VALUES (:c, :code, :votes) RETURNING id",
    c=company.company_id,
    code=code,
    votes=votes,
  )


async def event(
  session: AsyncSession,
  company: Seeded,
  kind: str,
  day: date | str,
  *,
  cls: UUID | None = None,
  from_: UUID | None = None,
  to: UUID | None = None,
  shares: tuple[int, int] | None = None,
  reason: str | None = None,
  ratio: int | None = None,
  corrects: UUID | None = None,
  note: str | None = None,
) -> RowMapping:
  start, end = shares or (None, None)
  inserted = await session.execute(
    text("""
      INSERT INTO share_register_events
        (company_id, event_date, kind, share_class_id, from_party_id, to_party_id, range_start, range_end, transfer_reason, ratio,
         corrects_event_id, note, created_by)
      VALUES (:c, :day, :kind, :cls, :from, :to, :start, :end, :reason, :ratio, :corrects, :note, :u)
      RETURNING id, event_number, event_date, occurred_on
    """),
    {
      "c": company.company_id,
      "day": date.fromisoformat(day) if isinstance(day, str) else day,
      "kind": kind,
      "cls": cls,
      "from": from_,
      "to": to,
      "start": start,
      "end": end,
      "reason": reason,
      "ratio": ratio,
      "corrects": corrects,
      "note": note,
      "u": company.user_id,
    },
  )
  row = inserted.mappings().one()
  await commit_checks(session)
  return row


async def state(session: AsyncSession, company: Seeded, as_of: date | None = None) -> list[tuple[UUID, int, int]]:
  rows = await session.execute(
    text("SELECT party_id, range_start, range_end FROM share_register_state(:c, CAST(:as_of AS date))"), {"c": company.company_id, "as_of": as_of}
  )
  return [(r.party_id, r.range_start, r.range_end) for r in rows]


async def notes(session: AsyncSession, company: Seeded) -> Sequence[Any]:
  rows = await session.execute(
    text("""
      SELECT event_number, note, event_date, stockholm_today() AS today, created_by
        FROM share_register_events WHERE company_id = :c AND kind = 'anteckning' ORDER BY event_number
    """),
    {"c": company.company_id},
  )
  return rows.all()


async def insert_private(session: AsyncSession, company: Seeded, party_id: UUID, *, city: str | None = None, hmac: str | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO party_person_private
        (party_id, company_id, personnummer_encrypted, personnummer_hmac, personnummer_masked, address_line1, city)
      VALUES (:p, :c, :encrypted, :hmac, :masked, :address, :city)
    """),
    {
      "p": party_id,
      "c": company.company_id,
      "encrypted": b"\x01" if hmac else None,
      "hmac": hmac,
      "masked": "XXXXXXXX-1234" if hmac else None,
      "address": "Storgatan 1" if city else None,
      "city": city,
    },
  )
