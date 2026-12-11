"""Port of tests/pg/corporate-meetings.pg.test.ts: meetings, decisions and minutes (migration
20261030010000_corporate_meetings.sql, ABL 7:48, 8:24-26).

All cases run against the kept schema: corporate_meetings_guard and corporate_decisions_guard (status draft -> held ->
signed, board numbering when held, signed minutes frozen, minutes out for BankID signing frozen), the CHECKs, the
board-number unique index and pending_operations_operation_type_check.

RLS for a session (withUserContext) is the CompanyScoped hook, company_scope (PLAN 4.2): reads as ORM selects in the
scope, writes as raw SQL under it, where the kept enforce_company_writer_role answers a viewer with 42501. Where
Accounted's DELETE policy hid a held meeting from its own member (rowCount 0), the guard refuses the delete
(CORPORATE_MEETING_LOCKED) and the meeting stays, as DECISIONS bookkeeping.tests.01 and assets.tests.01 map it.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.platform import CorporateDecision, CorporateMeeting
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company, step
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def insert_meeting(session: AsyncSession, company: Seeded, kind: str = "styrelsemote") -> UUID:
  meeting_id = uuid4()
  organ = "bolagsstamma" if kind in ("arsstamma", "extra_stamma") else "styrelse"
  await run(
    session,
    """
    INSERT INTO corporate_meetings (id, company_id, kind, organ, meeting_date, created_by)
    VALUES (:id, :c, :kind, :organ, '2027-03-01', :u)
    """,
    id=meeting_id,
    c=company.company_id,
    kind=kind,
    organ=organ,
    u=company.user_id,
  )
  return meeting_id


async def insert_decision(session: AsyncSession, company_id: UUID, meeting_id: UUID, item: int = 1) -> UUID:
  decision_id = uuid4()
  await run(
    session,
    """
    INSERT INTO corporate_decisions (id, company_id, meeting_id, item_number, kind, title, payload)
    VALUES (:id, :c, :m, :item, 'ovrigt', 'Mötets öppnande', '{"topic":"oppnande"}'::jsonb)
    """,
    id=decision_id,
    c=company_id,
    m=meeting_id,
    item=item,
  )
  return decision_id


async def hold(session: AsyncSession, meeting_id: UUID) -> int | None:
  async with session.begin_nested():
    return (
      await session.execute(text("UPDATE corporate_meetings SET status = 'held', held_at = now() WHERE id = :id RETURNING sequence_number"), {"id": meeting_id})
    ).scalar_one()


async def sign(session: AsyncSession, meeting_id: UUID) -> None:
  await run(session, "UPDATE corporate_meetings SET status = 'signed', signed_at = now(), signature_names = 'Anna Ek' WHERE id = :id", id=meeting_id)


async def insert_document(session: AsyncSession, company: Seeded) -> UUID:
  doc_id = uuid4()
  await run(
    session,
    """
    INSERT INTO document_attachments
      (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
    VALUES (:id, :u, :c, 'Protokoll.pdf', 'application/pdf', 2048, :path, :sha, 'file_upload')
    """,
    id=doc_id,
    u=company.user_id,
    c=company.company_id,
    path=f"documents/{company.company_id}/{doc_id}.pdf",
    sha="b" * 64,
  )
  return doc_id


async def insert_signing_request(session: AsyncSession, company: Seeded) -> UUID:
  doc_id = await insert_document(session, company)
  request_id = uuid4()
  await run(
    session,
    """
    INSERT INTO signing_requests (id, company_id, created_by, created_via, document_id, document_sha256, title, expires_at)
    VALUES (:id, :c, :u, 'app', :doc, :sha, 'Protokoll', now() + interval '14 days')
    """,
    id=request_id,
    c=company.company_id,
    u=company.user_id,
    doc=doc_id,
    sha="b" * 64,
  )
  return request_id


async def meeting_ids(session: AsyncSession, meeting_id: UUID) -> list[UUID]:
  return list((await session.execute(select(CorporateMeeting.id).where(CorporateMeeting.id == meeting_id))).scalars())


async def decision_ids(session: AsyncSession, meeting_id: UUID) -> list[UUID]:
  return list((await session.execute(select(CorporateDecision.id).where(CorporateDecision.meeting_id == meeting_id))).scalars())


class TestSchema:
  async def test_allows_the_four_pending_operation_types(self, session: AsyncSession) -> None:
    definition = await scalar(
      session,
      """
      SELECT pg_get_constraintdef(oid) FROM pg_constraint
       WHERE conrelid = 'public.pending_operations'::regclass AND conname = 'pending_operations_operation_type_check'
      """,
    )
    for operation in ("create_corporate_meeting", "update_corporate_meeting", "record_corporate_decision", "hold_corporate_meeting"):
      assert operation in definition

  async def test_ties_the_body_to_the_kind_and_refuses_an_unknown_decision_kind(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session) as refusal:
      await session.execute(
        text("INSERT INTO corporate_meetings (company_id, kind, organ, meeting_date) VALUES (:c, 'arsstamma', 'styrelse', '2027-05-10')"),
        {"c": a.company_id},
      )
    assert refusal.sqlstate == "23514"
    meeting_id = await insert_meeting(session, a)
    async with refused(session) as refusal:
      await session.execute(
        text("INSERT INTO corporate_decisions (company_id, meeting_id, item_number, kind, title) VALUES (:c, :m, 1, 'fest', 'Fest')"),
        {"c": a.company_id, "m": meeting_id},
      )
    assert refusal.sqlstate == "23514"

  async def test_starts_every_meeting_as_an_unnumbered_draft(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(
        text(
          """
          INSERT INTO corporate_meetings (company_id, kind, organ, meeting_date, status, held_at)
          VALUES (:c, 'styrelsemote', 'styrelse', '2027-03-01', 'held', now())
          """
        ),
        {"c": a.company_id},
      )
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(
        text(
          "INSERT INTO corporate_meetings (company_id, kind, organ, meeting_date, sequence_number) VALUES (:c, 'styrelsemote', 'styrelse', '2027-03-01', 7)"
        ),
        {"c": a.company_id},
      )


class TestRls:
  async def test_shows_a_company_only_its_own_meetings_and_decisions(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    await insert_decision(session, a.company_id, meeting_id)
    async with company_scope(session, b.user_id, b.company_id):
      assert await meeting_ids(session, meeting_id) == []
      assert await decision_ids(session, meeting_id) == []
    async with company_scope(session, a.user_id, a.company_id):
      assert len(await decision_ids(session, meeting_id)) == 1

  async def test_refuses_a_decision_hung_on_another_companys_meeting(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    smuggle = text("INSERT INTO corporate_decisions (company_id, meeting_id, item_number, kind, title) VALUES (:c, :m, 1, 'ovrigt', 'Smuggel')")
    async with company_scope(session, b.user_id, b.company_id):
      async with refused(session):
        await session.execute(smuggle, {"c": b.company_id, "m": meeting_id})
    async with refused(session, "CORPORATE_MEETING_NOT_FOUND"):
      await session.execute(smuggle, {"c": b.company_id, "m": meeting_id})

  async def test_lets_a_viewer_read_the_meetings_but_not_write_them(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    viewer = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer, "viewer")
    async with company_scope(session, viewer, a.company_id):
      assert len(await meeting_ids(session, meeting_id)) == 1
      async with refused(session) as refusal:
        await session.execute(text("UPDATE corporate_meetings SET place = 'Ändrad' WHERE id = :id"), {"id": meeting_id})
    assert refusal.sqlstate == "42501"

  async def test_lets_the_member_write_a_draft_and_its_decisions(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    async with company_scope(session, a.user_id, a.company_id):
      await run(session, "UPDATE corporate_meetings SET place = 'Kontoret' WHERE id = :id", id=meeting_id)
      await run(
        session,
        "INSERT INTO corporate_decisions (company_id, meeting_id, item_number, kind, title) VALUES (:c, :m, 1, 'ovrigt', 'Öppnande')",
        c=a.company_id,
        m=meeting_id,
      )
      place = (await session.execute(select(CorporateMeeting.place).where(CorporateMeeting.id == meeting_id))).scalar_one()
    assert place == "Kontoret"


class TestBoardMinutesInNumericalOrder:
  async def test_numbers_board_meetings_per_company_when_held_and_never_a_stamma(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    other = await seed_company(session)
    first = await insert_meeting(session, company, "styrelsemote")
    second = await insert_meeting(session, company, "styrelsemote")
    per_capsulam = await insert_meeting(session, company, "per_capsulam")
    stamma = await insert_meeting(session, company, "extra_stamma")
    elsewhere = await insert_meeting(session, other, "styrelsemote")
    assert await hold(session, second) == 1
    assert await hold(session, first) == 2
    assert await hold(session, per_capsulam) == 3
    assert await hold(session, stamma) is None
    assert await hold(session, elsewhere) == 1

  async def test_never_takes_a_number_by_hand_and_the_number_is_unique_per_company(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    held = await insert_meeting(session, company, "styrelsemote")
    await hold(session, held)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_meetings SET sequence_number = 9 WHERE id = :id"), {"id": held})
    draft = await insert_meeting(session, company, "styrelsemote")
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_meetings SET sequence_number = 1 WHERE id = :id"), {"id": draft})
    definition = await scalar(session, "SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid = 'public.corporate_meetings_board_number'::regclass")
    assert "UNIQUE INDEX" in definition
    assert "(company_id, sequence_number)" in definition


class TestStatusAndDeletion:
  async def test_deletes_a_draft_with_its_decisions_never_a_held_meeting(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    draft = await insert_meeting(session, a)
    await insert_decision(session, a.company_id, draft)
    async with company_scope(session, a.user_id, a.company_id):
      async with session.begin_nested():
        deleted = (await session.execute(text("DELETE FROM corporate_meetings WHERE id = :id RETURNING id"), {"id": draft})).all()
      assert len(deleted) == 1
      assert await decision_ids(session, draft) == []

    held = await insert_meeting(session, a)
    await hold(session, held)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("DELETE FROM corporate_meetings WHERE id = :id"), {"id": held})
    # Accounted's DELETE policy hid a held meeting from its member (rowCount 0); here the guard refuses it.
    async with company_scope(session, a.user_id, a.company_id):
      async with refused(session, "CORPORATE_MEETING_LOCKED"):
        await session.execute(text("DELETE FROM corporate_meetings WHERE id = :id"), {"id": held})
      assert len(await meeting_ids(session, held)) == 1

  async def test_never_goes_back_to_draft_and_signs_only_a_held_meeting(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    draft = await insert_meeting(session, a)
    async with refused(session, "CORPORATE_MEETING_NOT_HELD"):
      await session.execute(text("UPDATE corporate_meetings SET status = 'signed', held_at = now(), signed_at = now() WHERE id = :id"), {"id": draft})
    await hold(session, draft)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_meetings SET status = 'draft' WHERE id = :id"), {"id": draft})

  async def test_lets_the_decisions_of_a_held_unsigned_meeting_change(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    decision_id = await insert_decision(session, a.company_id, meeting_id)
    await hold(session, meeting_id)
    await run(session, "UPDATE corporate_decisions SET outcome = 'avslagen' WHERE id = :id", id=decision_id)
    another = await insert_meeting(session, a)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_decisions SET meeting_id = :m WHERE id = :id"), {"id": decision_id, "m": another})


class TestSignedMinutesAreImmutable:
  async def test_refuses_any_change_to_signed_minutes_their_decisions_and_their_deletion(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    meeting_id = await insert_meeting(session, a, "extra_stamma")
    decision_id = await insert_decision(session, a.company_id, meeting_id)
    await hold(session, meeting_id)
    await sign(session, meeting_id)
    for sql in (
      "UPDATE corporate_meetings SET place = 'Annan' WHERE id = :m",
      "UPDATE corporate_meetings SET status = 'held' WHERE id = :m",
      "UPDATE corporate_decisions SET text = 'Ändrad' WHERE id = :d",
      "DELETE FROM corporate_decisions WHERE id = :d",
    ):
      async with refused(session, "CORPORATE_MEETING_LOCKED"):
        await session.execute(text(sql), {"m": meeting_id, "d": decision_id})
    with pytest.raises(Exception, match="CORPORATE_MEETING_LOCKED"):
      await insert_decision(session, a.company_id, meeting_id, 2)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("DELETE FROM corporate_meetings WHERE id = :id"), {"id": meeting_id})

  async def test_fills_in_a_signed_copy_once_never_replaces_it(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    await hold(session, meeting_id)
    await sign(session, meeting_id)
    first = await insert_document(session, a)
    await run(session, "UPDATE corporate_meetings SET signed_document_id = :doc WHERE id = :id", id=meeting_id, doc=first)
    second = await insert_document(session, a)
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_meetings SET signed_document_id = :doc WHERE id = :id"), {"id": meeting_id, "doc": second})


class TestMinutesOutForBankIdSigning:
  async def test_freezes_the_minutes_while_the_request_runs_and_lets_it_end_or_complete(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    meeting_id = await insert_meeting(session, a)
    decision_id = await insert_decision(session, a.company_id, meeting_id)
    request_id = await insert_signing_request(session, a)
    attach = text("UPDATE corporate_meetings SET signing_request_id = :r WHERE id = :id")
    async with refused(session, "CORPORATE_MEETING_NOT_HELD"):
      await session.execute(attach, {"id": meeting_id, "r": request_id})
    await hold(session, meeting_id)
    await step(session, attach, {"id": meeting_id, "r": request_id})
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_meetings SET place = 'Annan' WHERE id = :id"), {"id": meeting_id})
    async with refused(session, "CORPORATE_MEETING_LOCKED"):
      await session.execute(text("UPDATE corporate_decisions SET outcome = 'avslagen' WHERE id = :id"), {"id": decision_id})
    # The request was cancelled: the minutes open again.
    await run(session, "UPDATE corporate_meetings SET signing_request_id = NULL WHERE id = :id", id=meeting_id)
    await run(session, "UPDATE corporate_decisions SET outcome = 'avslagen' WHERE id = :id", id=decision_id)
    # A new request completes: the minutes are signed under it.
    following = await insert_signing_request(session, a)
    await step(session, attach, {"id": meeting_id, "r": following})
    await sign(session, meeting_id)
    row = (await session.execute(text("SELECT status, signing_request_id FROM corporate_meetings WHERE id = :id"), {"id": meeting_id})).one()
    assert (row.status, row.signing_request_id) == ("signed", following)
