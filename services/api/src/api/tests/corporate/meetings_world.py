"""A company with meetings on real rows, for the tests of the meeting services. The aktiebok, the roles and the register's people
(corporate.api.04/05) answer what the TS mocks did."""

import json
from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import people, service, share_register
from api.corporate.meetings import signing, store
from api.corporate.meetings.types import MeetingRecord
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2027-03-01"


class MeetingWorld:
  def __init__(self, session: AsyncSession, ctx: OperationContext, period: str, anna: str, bo: str) -> None:
    self.session, self.ctx, self.period, self.anna, self.bo = session, ctx, period, anna, bo
    self.holders: list[dict[str, Any]] = [{"party_id": anna, "shares": 1000, "votes": 1000}]
    self.roles = [self.role("r1", anna, "Anna Ek", "styrelseledamot")]
    self.asked: list[str | None] = []
    self.registered: list[Any] = []

  @staticmethod
  def role(role_id: str, party_id: str, name: str, role: str) -> dict[str, Any]:
    party = {"party_id": party_id, "name": name, "kind": "person", "org_number": None}
    dates = {"valid_from": "2020-01-10", "valid_to": None}
    return {"id": role_id, "party_id": party_id, "role": role, **dates, "decision_id": None, "details": {}, "party": party, "active": True}

  def register(self) -> dict[str, Any]:
    shares = sum(h["shares"] for h in self.holders)
    parties = {self.anna: {"name": "Anna Ek", "kind": "person", "email": "anna@example.com"}, self.bo: {"name": "Bo Ek", "kind": "person", "email": None}}
    return {"summary": {"total_shares": shares, "total_votes": shares, "holders": self.holders}, "parties": parties}

  async def rows(self, sql: str, **params: Any) -> Sequence[Any]:
    return (await self.session.execute(text(sql), {"c": self.ctx.company_id, **params})).all()

  async def meeting(self, **over: Any) -> str:
    """An årsstämma draft, chaired and minuted by Anna; `held` and the like go through the states the database lets it."""
    columns = {
      "kind": "arsstamma",
      "organ": "bolagsstamma",
      "meeting_date": "2027-05-10",
      "chair_party_id": self.anna,
      "secretary_party_id": self.anna,
      "fiscal_period_id": self.period,
      **over,
    }
    columns["meeting_date"] = date.fromisoformat(columns["meeting_date"])
    status, columns = columns.pop("status", "draft"), {k: UUID(v) if k.endswith("_id") and v else v for k, v in columns.items()}
    if "voting_list" in columns:
      columns["voting_list"] = json.dumps(columns["voting_list"])
    names = ", ".join(columns)
    values = ", ".join("CAST(:voting_list AS jsonb)" if k == "voting_list" else f":{k}" for k in columns)
    insert = f"INSERT INTO corporate_meetings (company_id, {names}) VALUES (:c, {values}) RETURNING id"
    meeting_id = str(await scalar(self.session, insert, c=self.ctx.company_id, **columns))
    if status in ("held", "signed"):
      await self.set(meeting_id, "status = 'held', held_at = now()")
    if status == "signed":
      await self.set(meeting_id, "status = 'signed', signed_at = now()")
    return meeting_id

  async def set(self, meeting_id: str, assignments: str, **params: Any) -> None:
    await self.session.execute(text(f"UPDATE corporate_meetings SET {assignments} WHERE id = :id"), {"id": UUID(meeting_id), **params})

  async def decision(self, meeting_id: str, item: int, kind: str, payload: dict[str, Any] | None = None) -> str:
    sql = """INSERT INTO corporate_decisions (company_id, meeting_id, item_number, kind, title, payload)
      VALUES (:c, :m, :i, :k, :k, CAST(:p AS jsonb)) RETURNING id"""
    return str(await scalar(self.session, sql, c=self.ctx.company_id, m=UUID(meeting_id), i=item, k=kind, p=json.dumps(payload or {})))

  async def record(self, meeting_id: str) -> MeetingRecord:
    found = await store.load_meeting_record(self.session, self.ctx.company_id, meeting_id)
    assert found is not None
    return found

  async def agenda(self, meeting_id: str) -> list[tuple[int, str]]:
    return [(d["item_number"], d["id"]) for d in await store.load_decision_records(self.session, self.ctx.company_id, meeting_id)]

  async def reminders(self, meeting_id: str) -> dict[str, str]:
    """Due date per deadline key of the meeting."""
    prefix = f"bolaget:meeting:{meeting_id}:"
    found = await self.rows("SELECT source_key, due_date FROM deadlines WHERE company_id = :c AND source_key LIKE :p", p=f"{prefix}%")
    return {r.source_key.removeprefix(prefix): r.due_date.isoformat() for r in found}

  async def signing_request(self, status: str = "open", *, expires: str = "14 days", sealed: bool = False) -> str:
    document = await self.document()
    sql = f"""INSERT INTO signing_requests
        (company_id, created_by, created_via, document_id, document_sha256, title, created_at, expires_at, status,
         completed_at, declined_at, cancelled_at, signed_document_id)
      VALUES (:c, :u, 'app', :d, :sha, 'Protokoll', now() - interval '20 days', now() + interval '{expires}', CAST(:s AS text),
        CASE WHEN :s = 'completed' THEN now() END,
        CASE WHEN :s = 'declined' THEN now() END, CASE WHEN :s = 'cancelled' THEN now() END, :sealed) RETURNING id"""
    sealed_id = await self.document() if sealed else None
    params = {"c": self.ctx.company_id, "u": self.ctx.user_id, "d": document, "sha": "b" * 64, "s": status, "sealed": sealed_id}
    return str(await scalar(self.session, sql, **params))

  async def document(self) -> UUID:
    sql = """INSERT INTO document_attachments (user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:u, :c, 'Protokoll.pdf', 'application/pdf', 2048, 'documents/x.pdf', :sha, 'file_upload') RETURNING id"""
    document_id: UUID = await scalar(self.session, sql, u=self.ctx.user_id, c=self.ctx.company_id, sha="b" * 64)
    return document_id


async def meeting_world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> MeetingWorld:
  seeded = await seed_company(session)
  insert = "INSERT INTO parties (company_id, user_id, display_name, kind) VALUES (:c, :u, :n, 'person') RETURNING id"
  anna, bo = [str(await scalar(session, insert, c=seeded.company_id, u=seeded.user_id, n=name)) for name in ("Anna Ek", "Bo Ek")]
  ctx = OperationContext(session=session, company_id=seeded.company_id, user_id=seeded.user_id, log=structlog.get_logger())
  world = MeetingWorld(session, ctx, str(seeded.fiscal_period_id), anna, bo)

  async def load_share_register_data(_ctx: Any, as_of: str | None = None) -> Any:
    world.asked.append(as_of)
    return world.register()

  async def load_roles(_ctx: Any, _as_of: str | None = None) -> Any:
    return {"roles": world.roles}

  async def ensure_register_party(_ctx: Any, ref: Any) -> str:
    world.registered.append(ref)
    return ref["party_id"] or world.bo

  monkeypatch.setattr(share_register, "load_share_register_data", load_share_register_data)
  monkeypatch.setattr(service, "load_roles", load_roles)
  monkeypatch.setattr(people, "ensure_register_party", ensure_register_party)
  for module in (store, signing):
    monkeypatch.setattr(module, "today_iso_stockholm", lambda: TODAY)
  return world
