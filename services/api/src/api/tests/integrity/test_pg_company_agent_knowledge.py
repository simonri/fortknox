"""Port of tests/pg/company-agent-knowledge.pg.test.ts (its scenario is tests/pg/company-agent-knowledge.sql):
what a company's agents know (company_agent_knowledge).

The SQL ran as one DO block as the owner, then a viewer, then another company's owner, all under RLS. Here:

- kept: the guard_company_agent_knowledge trigger (a live, top-level pack to add one; the choice changes only
  whether it is included), the agent_id CHECK, and the viewer's read of the company's two choices;
- dropped (RLS, PLAN 4.1 step 4; tenancy's service checks and the policy rows company_agent_knowledge_* cover
  them): the cross-company insert, the viewer's insert and delete, and another company seeing none of it.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import as_user, refused, scalar
from api.tests.integrity.knowledge_rows import company_with_owner, insert_atom, insert_row, member_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LIVE = "horizontal/knowledge-test-live"
REF = "horizontal/knowledge-test-live/ref"
OFF = "horizontal/knowledge-test-off"


async def _setup(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  owner, company_a = await company_with_owner(session, "Knowledge test A")
  viewer = await member_of(session, company_a, "viewer")
  await company_with_owner(session, "Knowledge test B")
  await insert_atom(session, LIVE, "horizontal", "Live pack", "A live pack.")
  await insert_atom(session, REF, "horizontal", "Reference", "A reference.", parent_atom_id=LIVE)
  await insert_atom(session, OFF, "horizontal", "Withdrawn pack", "Off.", is_active=False)
  return owner, viewer, company_a


async def _choice(session: AsyncSession, company_id: UUID, agent_id: str, atom_id: str, included: bool) -> UUID:
  return await insert_row(session, "company_agent_knowledge", company_id=company_id, agent_id=agent_id, atom_id=atom_id, included=included)


async def test_what_a_companys_agents_know(session: AsyncSession) -> None:
  owner, viewer, company_a = await _setup(session)
  async with as_user(session, owner, company_a):
    choice_id = await _choice(session, company_a, "quarterly-vat-review", LIVE, True)
    # taking a default away needs no live pack
    await _choice(session, company_a, "quarterly-vat-review", OFF, False)

    async with refused(session, "Knowledge pack is unavailable") as withdrawn:  # A withdrawn pack was added
      await _choice(session, company_a, "bookkeep", OFF, True)
    assert withdrawn.sqlstate == "23514"
    async with refused(session, "Knowledge pack is unavailable") as reference:  # A reference file was added as a pack
      await _choice(session, company_a, "bookkeep", REF, True)
    assert reference.sqlstate == "23514"
    async with refused(session) as malformed:  # A malformed agent id was accepted
      await _choice(session, company_a, "Bad Agent!", LIVE, True)
    assert (malformed.sqlstate, malformed.constraint) == ("23514", "company_agent_knowledge_agent_id_check")
    async with refused(session, "changes only whether it is included") as moved:  # A choice moved to another agent
      await session.execute(text("UPDATE company_agent_knowledge SET agent_id = 'bookkeep' WHERE id = :id"), {"id": choice_id})
    assert moved.sqlstate == "42501"
    await session.execute(text("UPDATE company_agent_knowledge SET included = false WHERE id = :id"), {"id": choice_id})
    assert await scalar(session, "SELECT included FROM company_agent_knowledge WHERE id = :id", id=choice_id) is False

  # a viewer reads the choices
  async with as_user(session, viewer, company_a):
    assert await scalar(session, "SELECT count(*) FROM company_agent_knowledge WHERE company_id = :c", c=company_a) == 2
