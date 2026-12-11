"""Port of tests/pg/intake-arrivals.pg.test.ts: arrivals + arrival_outputs (20261016051000), one row per delivery into a
company and what it produced. Members read and record their own company's arrivals, strangers see nothing, nobody
changes or deletes a row while the company exists, (company, source, source_ref) is the idempotency key, and the
company's own deletion takes its arrivals with it.

RLS is dropped (PLAN 4.1 step 4). The policies' company halves run under tenancy's company_scope (PLAN 4.2): ORM reads
see only the member's company, and an ORM write of another company's row is refused before it reaches the database
(CrossTenantWriteError) where the WITH CHECK refused it. 'gives a member no UPDATE or DELETE at all' asserted the
missing grants (permission denied); here the kept append-only triggers refuse the member as they refuse everyone. The
service role is the trusted writer with no user context.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.platform import Arrival, ArrivalOutput, ArrivalOutputKind, ArrivalOutputRole
from api.tests.fixtures.pg import Seeded, as_user, insert_company, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_arrival(session: AsyncSession, company_id: UUID, *, source_ref: str | None = None, source: str = "intake_email") -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO arrivals (company_id, source, source_ref, received_at, sender, subject, fetched_by)
    VALUES (:c, :source, :ref, now(), '{"from":"faktura@leverantor.example"}'::jsonb, 'Faktura 1001',
            '{"type":"webhook","label":"resend-inbound"}'::jsonb)
    RETURNING id
    """,
    c=company_id,
    source=source,
    ref=source_ref or f"em_{uuid4()}",
  )


async def insert_output(session: AsyncSession, arrival_id: UUID, company_id: UUID, output_id: UUID | None = None) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role)
    VALUES (:a, :c, 'document', :o, 'attachment')
    RETURNING id
    """,
    a=arrival_id,
    c=company_id,
    o=output_id or uuid4(),
  )


async def count(session: AsyncSession, table: str, row_id: UUID) -> int:
  return await scalar(session, f"SELECT count(*) FROM {table} WHERE id = :id", id=row_id)


async def two_companies(session: AsyncSession) -> tuple[Seeded, Seeded, UUID, UUID]:
  a, b = await seed_company(session), await seed_company(session)
  arrival_a = await insert_arrival(session, a.company_id)
  output_a = await insert_output(session, arrival_a, a.company_id)
  return a, b, arrival_a, output_a


class TestIntakeArrivals:
  async def test_lets_a_member_record_an_arrival_and_its_output_and_read_them_back(self, session: AsyncSession) -> None:
    a, _, _, _ = await two_companies(session)
    async with company_scope(session, a.user_id, a.company_id):
      arrival_id = await insert_arrival(session, a.company_id)
      await insert_output(session, arrival_id, a.company_id)
      arrival = (await session.execute(select(Arrival.source, Arrival.subject).where(Arrival.id == arrival_id))).all()
      outputs = (await session.execute(select(ArrivalOutput.output_kind, ArrivalOutput.role).where(ArrivalOutput.arrival_id == arrival_id))).all()
    assert [tuple(r) for r in arrival] == [("intake_email", "Faktura 1001")]
    assert [tuple(r) for r in outputs] == [(ArrivalOutputKind.DOCUMENT, ArrivalOutputRole.ATTACHMENT)]

  async def test_keeps_one_companys_arrivals_out_of_another_companys_reach(self, session: AsyncSession) -> None:
    a, b, arrival_a, output_a = await two_companies(session)
    async with company_scope(session, b.user_id, b.company_id):
      seen_by_b = (
        len((await session.execute(select(Arrival.id).where(Arrival.id == arrival_a))).all()),
        len((await session.execute(select(ArrivalOutput.id).where(ArrivalOutput.id == output_a))).all()),
      )
    assert seen_by_b == (0, 0)

    stranger = await insert_user(session)
    async with company_scope(session, stranger, a.company_id):
      seen_by_stranger = len((await session.execute(select(Arrival.id).where(Arrival.company_id == a.company_id))).all())
    assert seen_by_stranger == 0

  async def test_refuses_an_arrival_or_an_output_written_into_another_company(self, session: AsyncSession) -> None:
    a, b, arrival_a, _ = await two_companies(session)
    async with company_scope(session, b.user_id, b.company_id):
      session.add(Arrival(company_id=a.company_id, source="intake_email", source_ref=f"em_{uuid4()}", received_at=text("now()")))
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge_all()
      session.add(
        ArrivalOutput(
          arrival_id=arrival_a,
          company_id=a.company_id,
          output_kind=ArrivalOutputKind.DOCUMENT,
          output_id=uuid4(),
          role=ArrivalOutputRole.ATTACHMENT,
        )
      )
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge_all()

  async def test_refuses_an_output_whose_company_is_not_its_arrivals_company(self, session: AsyncSession) -> None:
    # Even the trusted writer: the composite key ties an output to its arrival's company.
    _, b, arrival_a, _ = await two_companies(session)
    async with refused(session, "arrival_outputs_arrival_fkey"):
      await insert_output(session, arrival_a, b.company_id)

  async def test_is_idempotent_on_company_source_source_ref_and_on_arrival_kind_output(self, session: AsyncSession) -> None:
    a, b, _, _ = await two_companies(session)
    ref = f"em_{uuid4()}"
    first = await insert_arrival(session, a.company_id, source_ref=ref)
    async with refused(session, "arrivals_company_source_ref_key"):
      await insert_arrival(session, a.company_id, source_ref=ref)
    # ON CONFLICT DO NOTHING is the write path's way of saying "already here".
    again = await session.execute(
      text("""
        INSERT INTO arrivals (company_id, source, source_ref, received_at)
        VALUES (:c, 'intake_email', :ref, now())
        ON CONFLICT (company_id, source, source_ref) DO NOTHING RETURNING id
      """),
      {"c": a.company_id, "ref": ref},
    )
    assert again.all() == []
    # The same reference under another source, or in another company, is a different arrival.
    await insert_arrival(session, a.company_id, source_ref=ref, source="whatsapp")
    await insert_arrival(session, b.company_id, source_ref=ref)

    output_id = uuid4()
    await insert_output(session, first, a.company_id, output_id)
    async with refused(session, "arrival_outputs_unique"):
      await insert_output(session, first, a.company_id, output_id)

  async def test_refuses_every_update_and_delete_while_the_company_exists_even_for_the_service_role(self, session: AsyncSession) -> None:
    _, _, arrival_a, output_a = await two_companies(session)
    for statement in (
      "UPDATE arrivals SET subject = 'Ändrad' WHERE id = :id",
      "DELETE FROM arrivals WHERE id = :id",
    ):
      async with refused(session, "append-only"):
        await session.execute(text(statement), {"id": arrival_a})
    for statement in (
      "UPDATE arrival_outputs SET position = 3 WHERE id = :id",
      "DELETE FROM arrival_outputs WHERE id = :id",
    ):
      async with refused(session, "append-only"):
        await session.execute(text(statement), {"id": output_a})
    assert await count(session, "arrivals", arrival_a) == 1
    assert await count(session, "arrival_outputs", output_a) == 1

  async def test_gives_a_member_no_update_or_delete_at_all(self, session: AsyncSession) -> None:
    a, _, arrival_a, _ = await two_companies(session)
    async with as_user(session, a.user_id, a.company_id):
      async with refused(session, "append-only"):
        await session.execute(text("UPDATE arrivals SET subject = 'Ändrad' WHERE id = :id"), {"id": arrival_a})
      async with refused(session, "append-only"):
        await session.execute(text("DELETE FROM arrivals WHERE id = :id"), {"id": arrival_a})
    assert await count(session, "arrivals", arrival_a) == 1

  async def test_lets_the_service_role_record_an_arrival(self, session: AsyncSession) -> None:
    # Webhooks, crons, MCP.
    a, _, _, _ = await two_companies(session)
    arrival_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO arrivals (id, company_id, source, source_ref, received_at, original_path, original_sha256, original_mime, original_size)
        VALUES (:id, :c, 'peppol', :ref, now(), :path, :sha, 'application/xml', 120)
      """),
      {"id": arrival_id, "c": a.company_id, "ref": f"peppol-{arrival_id}", "path": f"documents/{a.company_id}/u/peppol.xml", "sha": "a" * 64},
    )
    assert await count(session, "arrivals", arrival_id) == 1

  async def test_checks_the_row_shape(self, session: AsyncSession) -> None:
    a, _, arrival_a, _ = await two_companies(session)

    async def insert(columns: str, values: str, **params: object) -> None:
      await session.execute(
        text(f"INSERT INTO arrivals (company_id, source, source_ref, received_at, {columns}) VALUES (:c, 'upload', :ref, now(), {values})"),
        {"c": a.company_id, "ref": str(uuid4()), **params},
      )

    # No original metadata without the original.
    async with refused(session, "arrivals_original_consistent"):
      await insert("original_sha256", ":sha", sha="b" * 64)
    async with refused(session, "original_sha256"):
      await insert("original_path, original_sha256", ":path, :sha", path="p", sha="NOT-A-HASH")
    async with refused(session, "sender"):
      await insert("sender", "'[]'::jsonb")
    async with refused(session, "output_kind"):
      await session.execute(
        text("INSERT INTO arrival_outputs (arrival_id, company_id, output_kind, output_id, role) VALUES (:a, :c, 'supplier', :o, 'attachment')"),
        {"a": arrival_a, "c": a.company_id, "o": uuid4()},
      )

  async def test_goes_with_its_company_the_companys_deletion_takes_arrivals_and_outputs(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    company = await insert_company(session, owner)
    await insert_company_member(session, company, owner)
    arrival = await insert_arrival(session, company)
    output = await insert_output(session, arrival, company)

    await session.execute(text("DELETE FROM companies WHERE id = :id"), {"id": company})

    assert await count(session, "arrivals", arrival) == 0
    assert await count(session, "arrival_outputs", output) == 0
