"""Port of tests/pg/company-question-operations.pg.test.ts: company_question_operations (migration 20261123135500), one row
per question and pending operation. A pair is linked once; a row leaves with its question, and with its operation.

- run (4 cases): the written link, the unique pair, the foreign keys and both cascades as plain SQL, written as the
  server writes them.
- run (tenancy gate, 1 case): the member's read of their own company's links was RLS; it is the CompanyScoped hook
  (api.companies.scoping.company_scope).
- not ported (2 cases): "refuses every write from a member" (42501 on INSERT, UPDATE, DELETE) and "gives an anonymous
  caller nothing" (anon's refused SELECT) asserted database roles. Fortknox has no client database role (PLAN 4.1
  step 4, DECISIONS platform.tests.01); the rows are written by the server only (src/lib/questions, agent's port).
"""

import hashlib
from datetime import datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyQuestionOperation
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company, set_active_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_question(session: AsyncSession, company_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO company_questions (company_id, question, fingerprint) VALUES (:c, 'Is there a written agreement?', :f) RETURNING id",
    c=company_id,
    f=hashlib.sha256(str(uuid4()).encode()).hexdigest(),
  )


async def insert_operation(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO pending_operations (user_id, company_id, operation_type, title, params)
    VALUES (:u, :c, 'create_supplier', 'Create supplier', '{}')
    RETURNING id
    """,
    u=user_id,
    c=company_id,
  )


async def link(session: AsyncSession, company_id: UUID, question_id: UUID, operation_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO company_question_operations (question_id, operation_id, company_id) VALUES (:q, :o, :c) RETURNING id",
    q=question_id,
    o=operation_id,
    c=company_id,
  )


class World:
  def __init__(self, seeded: Seeded, question_id: UUID, operation_id: UUID) -> None:
    self.user_id = seeded.user_id
    self.company_id = seeded.company_id
    self.question_id = question_id
    self.operation_id = operation_id


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  s = await seed_company(session)
  return World(s, await insert_question(session, s.company_id), await insert_operation(session, s.company_id, s.user_id))


class TestCompanyQuestionOperations:
  async def test_holds_a_link_written_by_the_server_with_when_it_was_made(self, session: AsyncSession, world: World) -> None:
    link_id = await link(session, world.company_id, world.question_id, world.operation_id)
    row = (
      await session.execute(text("SELECT question_id, operation_id, company_id, created_at FROM company_question_operations WHERE id = :id"), {"id": link_id})
    ).one()
    assert (row.question_id, row.operation_id, row.company_id) == (world.question_id, world.operation_id, world.company_id)
    assert isinstance(row.created_at, datetime)

  async def test_lets_members_read_their_own_companys_links_only(self, session: AsyncSession, world: World) -> None:
    mine = await link(session, world.company_id, world.question_id, world.operation_id)
    other = await seed_company(session)
    await link(session, other.company_id, await insert_question(session, other.company_id), await insert_operation(session, other.company_id, other.user_id))
    await set_active_company(session, world.user_id, world.company_id)

    async with company_scope(session, world.user_id, world.company_id):
      seen = (await session.execute(select(CompanyQuestionOperation.id))).scalars().all()
    assert seen == [mine]

  async def test_links_a_question_and_an_operation_once_and_each_of_them_to_several_of_the_other(self, session: AsyncSession, world: World) -> None:
    await link(session, world.company_id, world.question_id, world.operation_id)
    async with refused(session) as refusal:
      await link(session, world.company_id, world.question_id, world.operation_id)
    assert refusal.sqlstate == "23505"

    # The same question with another operation, and the same operation with another question.
    assert isinstance(await link(session, world.company_id, world.question_id, await insert_operation(session, world.company_id, world.user_id)), UUID)
    assert isinstance(await link(session, world.company_id, await insert_question(session, world.company_id), world.operation_id), UUID)

  async def test_needs_a_question_an_operation_and_a_company_that_exist(self, session: AsyncSession, world: World) -> None:
    for company_id, question_id, operation_id in [
      (world.company_id, uuid4(), world.operation_id),
      (world.company_id, world.question_id, uuid4()),
      (uuid4(), world.question_id, world.operation_id),
    ]:
      async with refused(session) as refusal:
        await link(session, company_id, question_id, operation_id)
      assert refusal.sqlstate == "23503"

  async def test_leaves_with_its_question_and_with_its_operation(self, session: AsyncSession, world: World) -> None:
    second = await insert_operation(session, world.company_id, world.user_id)
    await link(session, world.company_id, world.question_id, world.operation_id)
    await link(session, world.company_id, world.question_id, second)

    async def count() -> int:
      return await scalar(session, "SELECT count(*) FROM company_question_operations WHERE company_id = :c", c=world.company_id)

    assert await count() == 2
    # A pending operation may be deleted; its link goes with it.
    await session.execute(text("DELETE FROM pending_operations WHERE id = :id"), {"id": second})
    assert await count() == 1
    await session.execute(text("DELETE FROM company_questions WHERE id = :id"), {"id": world.question_id})
    assert await count() == 0
