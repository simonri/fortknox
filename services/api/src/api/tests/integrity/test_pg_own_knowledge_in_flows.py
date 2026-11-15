"""Port of tests/pg/own-knowledge-in-flows.pg.test.ts (its scenario is tests/pg/own-knowledge-in-flows.sql): a
company's own knowledge given to a flow (company_agent_knowledge.own_skill_id).

Every assertion of the SQL is kept: they are the guard_company_agent_knowledge trigger, the one-target CHECK, the
one-own-choice UNIQUE and the own_skill_id ON DELETE CASCADE, none of which RLS decided. The SQL ran the choices as
the owner under RLS; here they run in the owner's app.* context.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import as_user, refused, scalar
from api.tests.integrity.knowledge_rows import company_with_owner, insert_atom, insert_row, insert_skill
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PACK = "horizontal/own-knowledge-test-live"


async def test_own_knowledge_goes_to_flows_and_leaves_with_its_item(session: AsyncSession) -> None:
  owner, company_a = await company_with_owner(session, "Own knowledge test A")
  other, company_b = await company_with_owner(session, "Own knowledge test B")
  await insert_atom(session, PACK, "horizontal", "Live pack", "A live pack.")
  flow_id = await insert_skill(session, company_id=company_a, created_by=owner, name="Flow", description="A flow.", body="# Flow", kind="workflow")
  rules_id = await insert_skill(session, company_id=company_a, created_by=owner, name="Rules", description="Our rules.", body="# Rules", kind="rules")
  draft_rules_id = await insert_skill(
    session, company_id=company_a, created_by=owner, name="Draft rules", description="Not added.", body="# Draft", kind="rules", draft=True
  )
  workflow_item_id = await insert_skill(
    session, company_id=company_a, created_by=owner, name="Another flow", description="A flow, not knowledge.", body="# Flow 2", kind="workflow"
  )
  other_rules_id = await insert_skill(session, company_id=company_b, created_by=other, name="Their rules", description="Company B.", body="# B", kind="rules")
  own_flow = f"own/{flow_id}"

  async def own(agent_id: str, skill_id: UUID, included: bool = True) -> UUID:
    return await insert_row(session, "company_agent_knowledge", company_id=company_a, agent_id=agent_id, own_skill_id=skill_id, included=included)

  async with as_user(session, owner, company_a):
    # the company's own knowledge goes to its own flow, next to a pack
    await own(own_flow, rules_id)
    await insert_row(session, "company_agent_knowledge", company_id=company_a, agent_id=own_flow, atom_id=PACK, included=True)
    # and to a curated flow
    await own("bookkeep", rules_id)

    async with refused(session) as twice:  # The same own knowledge was added twice
      await own(own_flow, rules_id)
    assert (twice.sqlstate, twice.constraint) == ("23505", "company_agent_knowledge_one_own_choice")
    async with refused(session, "Own knowledge is unavailable") as draft:  # A draft was given to a flow
      await own("bookkeep", draft_rules_id)
    assert draft.sqlstate == "23514"
    async with refused(session, "Own knowledge is unavailable") as flow:  # A flow was given to a flow as knowledge
      await own("bookkeep", workflow_item_id)
    assert flow.sqlstate == "23514"
    async with refused(session, "Own knowledge is unavailable") as foreign:  # Another company's knowledge was given to a flow
      await own("bookkeep", other_rules_id)
    assert foreign.sqlstate == "23514"
    async with refused(session, "never a default") as taken_away:  # Own knowledge was taken away as if it were a default
      await own("month-end-close", rules_id, included=False)
    assert taken_away.sqlstate == "23514"
    async with refused(session) as both:  # A choice pointed at a pack and own knowledge at once
      await insert_row(session, "company_agent_knowledge", company_id=company_a, agent_id="month-end-close", atom_id=PACK, own_skill_id=rules_id, included=True)
    assert (both.sqlstate, both.constraint) == ("23514", "company_agent_knowledge_one_target")
    async with refused(session) as nothing:  # A choice pointed at nothing
      await insert_row(session, "company_agent_knowledge", company_id=company_a, agent_id="month-end-close", included=True)
    assert (nothing.sqlstate, nothing.constraint) == ("23514", "company_agent_knowledge_one_target")
    async with refused(session) as moved:  # A choice was moved to other knowledge
      await session.execute(text("UPDATE company_agent_knowledge SET own_skill_id = :d WHERE agent_id = 'bookkeep'"), {"d": draft_rules_id})
    assert moved.sqlstate in ("42501", "23514")

  # deleting the knowledge item takes it off every flow
  await session.execute(text("DELETE FROM company_skills WHERE id = :id"), {"id": rules_id})
  assert await scalar(session, "SELECT count(*) FROM company_agent_knowledge WHERE company_id = :c AND own_skill_id IS NOT NULL", c=company_a) == 0
  # Expected the pack choice to remain
  assert await scalar(session, "SELECT count(*) FROM company_agent_knowledge WHERE company_id = :c", c=company_a) == 1
