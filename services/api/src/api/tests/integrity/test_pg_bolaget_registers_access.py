"""The access policies of the Bolaget registers (Accounted migration 20261029210000_bolaget_registers): company_roles,
company_signatory_rules and company_group_links. Accounted had no pg test for them; these cases close their
view/insert/update policies at the tenancy module gate.

- view (USING company_id IN user_company_ids()): the CompanyScoped hook (company_scope) leaves another company's rows
  out of ORM SELECT and UPDATE.
- insert/update (WITH CHECK ... AND caller_can_write_company(company_id)): the kept aa_enforce_company_writer_role
  trigger refuses a viewer's and a stranger's write (42501) in the end-user context; a writing member's goes through.
"""

from collections.abc import Awaitable, Callable
from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyGroupLink, CompanyRole, CompanySignatoryRule
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Insert = Callable[[AsyncSession, UUID, UUID], Awaitable[UUID]]


async def insert_role(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  party = await scalar(
    session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Anna Andersson') RETURNING id", c=company_id, u=user_id
  )
  return await scalar(
    session,
    "INSERT INTO company_roles (company_id, party_id, role, source, created_by) VALUES (:c, :p, 'vd', 'person', :u) RETURNING id",
    c=company_id,
    p=party,
    u=user_id,
  )


async def insert_signatory_rule(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO company_signatory_rules (company_id, rule_text, source, created_by) VALUES (:c, 'Styrelsen', 'person', :u) RETURNING id",
    c=company_id,
    u=user_id,
  )


async def insert_group_link(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO company_group_links (company_id, user_id, relation, counterparty_name) VALUES (:c, :u, 'parent', 'Moderbolaget AB') RETURNING id",
    c=company_id,
    u=user_id,
  )


REGISTERS: list[tuple[str, type, Insert, str]] = [
  ("company_roles", CompanyRole, insert_role, "registered_at = CURRENT_DATE"),
  ("company_signatory_rules", CompanySignatoryRule, insert_signatory_rule, "valid_to = CURRENT_DATE"),
  ("company_group_links", CompanyGroupLink, insert_group_link, "notes = 'ändrad'"),
]


@pytest.mark.parametrize(("table", "model", "insert", "change"), REGISTERS, ids=[r[0] for r in REGISTERS])
class TestBolagetRegistersAccess:
  async def test_members_read_the_companys_rows_and_another_company_sees_none(
    self, session: AsyncSession, table: str, model: type, insert: Insert, change: str
  ) -> None:
    s = await seed_company(session)
    row_id = await insert(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    other = await seed_company(session)

    async def ids(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list((await session.execute(select(model.id))).scalars())  # type: ignore[attr-defined]

    assert await ids(s.user_id, s.company_id) == [row_id]
    assert await ids(viewer, s.company_id) == [row_id]
    assert await ids(other.user_id, other.company_id) == []

  async def test_a_writing_member_inserts_and_updates(self, session: AsyncSession, table: str, model: type, insert: Insert, change: str) -> None:
    s = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")
    async with as_user(session, member, s.company_id):
      row_id = await insert(session, s.company_id, member)
      changed = await session.execute(text(f"UPDATE {table} SET {change} WHERE id = :id"), {"id": row_id})
    assert changed.rowcount == 1  # type: ignore[attr-defined]

  async def test_refuses_a_viewers_insert_and_update(self, session: AsyncSession, table: str, model: type, insert: Insert, change: str) -> None:
    s = await seed_company(session)
    row_id = await insert(session, s.company_id, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    async with as_user(session, viewer, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, s.company_id, viewer)
      assert refusal.sqlstate == "42501"
      async with refused(session, "row-level security"):
        await session.execute(text(f"UPDATE {table} SET {change} WHERE id = :id"), {"id": row_id})

  async def test_refuses_a_strangers_insert_and_leaves_another_companys_row_out_of_an_update(
    self, session: AsyncSession, table: str, model: type, insert: Insert, change: str
  ) -> None:
    s = await seed_company(session)
    row_id = await insert(session, s.company_id, s.user_id)
    other = await seed_company(session)
    async with as_user(session, other.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert(session, s.company_id, other.user_id)
    assert refusal.sqlstate == "42501"
    async with company_scope(session, other.user_id, other.company_id):
      changed = await session.execute(update(model).where(model.id == row_id).values(updated_at=text("now()")))  # type: ignore[attr-defined]
    assert changed.rowcount == 0  # type: ignore[attr-defined]
