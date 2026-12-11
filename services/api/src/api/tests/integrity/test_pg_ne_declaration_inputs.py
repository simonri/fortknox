"""Port of tests/pg/ne-declaration-inputs.pg.test.ts (20261119235300_ne_declaration_inputs.sql): members read,
writing members write in their own name, viewers and strangers do not, the object CHECK, one row per räkenskapsår,
the period belonging to the same company, and the audit trail.

RLS for a session is the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2): the reads are ORM
statements on NeDeclarationInput, and a stranger reads in the scope of their own company. A viewer's write is refused
by the kept aa_enforce_company_writer_role trigger (42501, 'row-level security: no write access'). The viewer's move
of a row into a company they write matches nothing in the scope of that company, as the USING clause matched nothing;
in the scope of the row's company a unit-of-work flush is refused (CrossTenantWriteError), as the WITH CHECK
refused it, but a bulk UPDATE there is not (the writer-role trigger reads only NEW.company_id): pinned as today's
behavior, FOLLOWUPS platform.tests.09 part 2 (tenancy).

The policies' `updated_by = auth.uid()` (a write in someone else's name) has no RLS to live in: it is the door's,
closing.api.12's saveNeDeclarationInputs (stub api.closing.ne_declaration_inputs.save_ne_declaration_inputs), so that
half of 'refuses a write in someone else's name and a viewer's write' is a needs_stub test of its own; the viewer half
runs.

Dropped under PLAN 4.1 step 4 (1 case): 'is never deleted by a member: no DELETE grant or policy' asserted a missing
DELETE grant to the authenticated role; Fortknox has no client database role (DECISIONS platform.tests.01) and no
door deletes the row.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.closing.ne_declaration_inputs import save_ne_declaration_inputs
from api.common.port_stub import PortStub
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.platform import NeDeclarationInput
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company, step
from sqlalchemy import Select, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INPUTS = '{"category":"full","priorYearSchablonavdrag":61250,"pfondExistingFonder":[{"year":2023,"balance":40000}]}'
INPUTS_PARSED = {"category": "full", "priorYearSchablonavdrag": 61250, "pfondExistingFonder": [{"year": 2023, "balance": 40000}]}

INSERT = "INSERT INTO ne_declaration_inputs (company_id, fiscal_period_id, inputs, updated_by) VALUES (:c, :p, CAST(:inputs AS jsonb), :u) RETURNING id"


async def insert_inputs(session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID, inputs: str = INPUTS) -> UUID:
  return (await session.execute(text(INSERT), {"c": company_id, "p": period_id, "u": user_id, "inputs": inputs})).scalar_one()


def inputs_of(period_id: UUID) -> Select[Any]:
  return select(NeDeclarationInput.inputs).where(NeDeclarationInput.fiscal_period_id == period_id)


class TestNeDeclarationInputsRls:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    stranger = await seed_company(session)

    async with company_scope(session, s.user_id, s.company_id):
      assert (await session.execute(inputs_of(s.fiscal_period_id))).scalars().all() == [INPUTS_PARSED]
    async with company_scope(session, stranger.user_id, stranger.company_id):
      assert (await session.execute(inputs_of(s.fiscal_period_id))).scalars().all() == []

  async def test_lets_a_member_write_in_their_own_name_upserting_the_one_row_per_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with company_scope(session, member, s.company_id):
      for inputs in ('{"category":"full"}', '{"category":"pensioner"}'):
        await session.execute(
          text("""
            INSERT INTO ne_declaration_inputs (company_id, fiscal_period_id, inputs, updated_by)
            VALUES (:c, :p, CAST(:inputs AS jsonb), :u)
            ON CONFLICT (company_id, fiscal_period_id)
            DO UPDATE SET inputs = EXCLUDED.inputs, updated_by = EXCLUDED.updated_by
          """),
          {"c": s.company_id, "p": s.fiscal_period_id, "u": member, "inputs": inputs},
        )
      assert (await session.execute(inputs_of(s.fiscal_period_id))).scalars().all() == [{"category": "pensioner"}]

  async def test_refuses_a_viewers_write(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with company_scope(session, viewer, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await session.execute(
          text("INSERT INTO ne_declaration_inputs (company_id, fiscal_period_id, updated_by) VALUES (:c, :p, :u)"),
          {"c": s.company_id, "p": s.fiscal_period_id, "u": viewer},
        )
    assert refusal.sqlstate == "42501"

  @pytest.mark.needs_stub("api.closing.ne_declaration_inputs.save_ne_declaration_inputs")
  async def test_refuses_a_write_in_someone_elses_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # The door refuses any form but enskild firma before it writes (assertFilesNe): the refusal must be the name's.
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :id"), {"id": s.company_id})
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with as_user(session, member, s.company_id):
      with pytest.raises(Exception) as raised:
        async with session.begin_nested():
          await save_ne_declaration_inputs(session, s.company_id, s.fiscal_period_id, s.user_id, {"category": "full"})
    assert not isinstance(raised.value, PortStub)
    assert type(raised.value).__name__ != "EfDeclarationNotApplicableError"
    assert (await session.execute(inputs_of(s.fiscal_period_id))).scalars().all() == []

  async def test_refuses_a_viewers_move_of_a_row_into_a_company_they_write(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    row_id = await insert_inputs(session, a.company_id, a.fiscal_period_id, a.user_id)
    await insert_company_member(session, a.company_id, b.user_id, "viewer")

    move = (
      update(NeDeclarationInput)
      .where(NeDeclarationInput.id == row_id)
      .values(company_id=b.company_id, fiscal_period_id=b.fiscal_period_id, updated_by=b.user_id)
      .execution_options(synchronize_session=False)
    )
    async with company_scope(session, b.user_id, b.company_id):
      assert (await session.execute(move)).rowcount == 0  # type: ignore[attr-defined]

    async with company_scope(session, b.user_id, a.company_id):
      row = (await session.execute(select(NeDeclarationInput).where(NeDeclarationInput.id == row_id))).scalar_one()
      row.company_id = b.company_id
      row.fiscal_period_id = b.fiscal_period_id
      row.updated_by = b.user_id
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge(row)

    company = (await session.execute(text("SELECT company_id FROM ne_declaration_inputs WHERE id = :id"), {"id": row_id})).scalar_one()
    assert company == a.company_id

  async def test_a_bulk_move_in_the_rows_company_scope_is_not_refused_today(self, session: AsyncSession) -> None:
    """The gap FOLLOWUPS names (platform.tests.09 part 2, tenancy): the policy's USING refused a viewer's UPDATE of a's
    row, but aa_enforce_company_writer_role checks only NEW.company_id and the scope hook only filters by the row's
    company, so a bulk UPDATE in a's scope by a viewer of a who writes b moves the row. Pinned so the fix shows."""
    a = await seed_company(session)
    b = await seed_company(session)
    row_id = await insert_inputs(session, a.company_id, a.fiscal_period_id, a.user_id)
    await insert_company_member(session, a.company_id, b.user_id, "viewer")
    async with company_scope(session, b.user_id, a.company_id):
      moved = await session.execute(
        update(NeDeclarationInput)
        .where(NeDeclarationInput.id == row_id)
        .values(company_id=b.company_id, fiscal_period_id=b.fiscal_period_id, updated_by=b.user_id)
        .execution_options(synchronize_session=False)
      )
    assert moved.rowcount == 1  # type: ignore[attr-defined]


class TestNeDeclarationInputsConstraintsAndAudit:
  async def test_keeps_one_row_per_rakenskapsar(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    async with refused(session, "period_key"):
      await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)

  async def test_refuses_a_fiscal_period_of_another_company(self, session: AsyncSession) -> None:
    own = await seed_company(session)
    other = await seed_company(session)
    async with refused(session, "fiscal_period_fkey"):
      await insert_inputs(session, own.company_id, other.fiscal_period_id, own.user_id)

  @pytest.mark.parametrize("inputs", ["[1, 2]", "12", '{"note":"' + "a" * 9000 + '"}'], ids=["a list", "a number", "more than 8 KiB"])
  async def test_refuses_inputs_that_are(self, session: AsyncSession, inputs: str) -> None:
    s = await seed_company(session)
    async with refused(session, "inputs_check"):
      await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id, inputs)

  async def test_stays_editable_after_the_rakenskapsar_is_closed(self, session: AsyncSession) -> None:
    s = await seed_company(session, is_closed=True)
    row_id = await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    async with company_scope(session, s.user_id, s.company_id):
      written = await session.execute(
        update(NeDeclarationInput).where(NeDeclarationInput.id == row_id).values(inputs={}, updated_by=s.user_id).execution_options(synchronize_session=False)
      )
    assert written.rowcount == 1  # type: ignore[attr-defined]

  async def test_writes_every_change_to_audit_log_with_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = uuid4()
    await step(
      session,
      text("INSERT INTO ne_declaration_inputs (id, company_id, fiscal_period_id, inputs, updated_by) VALUES (:id, :c, :p, CAST(:inputs AS jsonb), :u)"),
      {"id": row_id, "c": s.company_id, "p": s.fiscal_period_id, "u": s.user_id, "inputs": INPUTS},
    )
    await step(session, text("UPDATE ne_declaration_inputs SET inputs = '{}'::jsonb WHERE id = :id"), {"id": row_id})
    rows = (
      await session.execute(
        text("""
          SELECT action, company_id FROM audit_log
          WHERE table_name = 'ne_declaration_inputs' AND record_id = :id
          ORDER BY created_at, xmin::text::bigint
        """),
        {"id": row_id},
      )
    ).all()
    assert [tuple(r) for r in rows] == [("INSERT", s.company_id), ("UPDATE", s.company_id)]
