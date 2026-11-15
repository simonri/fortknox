"""Port of tests/pg/community-feedback.pg.test.ts (its scenario is tests/pg/community-feedback.sql): community
upvotes (community_feedback), the frozen kind of a submission and community_item_stats().

The SQL was one DO block across an author, a voter, a viewer and another company's user under RLS and `SET ROLE
authenticated`. Here:

- kept: the kind CHECK, the vote/take-back/vote-again updates, one row per person and item, votes only on live
  community items and staying on their item (guard_community_feedback), the viewer's and the other company's own
  votes, and the audit row;
- needs_stub: the community_item_stats() assertions (votes, kind, author data, live items only), a python_service
  (api.agent.service.community_item_stats), in a test of their own over the same scenario;
- strict xfail, expected value kept: the frozen kind of a submitted item. freeze_company_skill_kind refuses it only for
  `current_user = 'authenticated'`, a role Fortknox does not have (FOLLOWUPS);
- dropped (RLS and grants, PLAN 4.1 step 4; the community_feedback_* policy rows): a vote cast for someone else, a
  vote moved to or cast from a company the voter is not in, each person seeing only their own row, and anon's
  EXECUTE on community_item_stats().
"""

from dataclasses import dataclass
from uuid import UUID

import pytest
from api.agent.service import community_item_stats
from api.tests.fixtures.pg import as_user, insert_user, refused, scalar
from api.tests.integrity.knowledge_rows import company_with_owner, insert_atom, insert_row, insert_skill, insert_team, member_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LIVE = "community/feedback-test-live"
OFF = "community/feedback-test-off"
PACK = "vertical/feedback-test-pack"


@dataclass(frozen=True, slots=True)
class People:
  author: UUID
  voter: UUID
  viewer: UUID
  other: UUID
  company_a: UUID
  company_b: UUID


async def _people(session: AsyncSession) -> People:
  author = await insert_user(session)
  firm_id = await insert_team(session, author, "Feedback test firm", kind="byra")
  _, company_a = await company_with_owner(session, "Feedback test A", team_id=firm_id, owner=author)
  other, company_b = await company_with_owner(session, "Feedback test B")
  voter = await member_of(session, company_a, "member")
  viewer = await member_of(session, company_a, "viewer")
  await insert_atom(session, LIVE, "community", "Live item", "A live item.")
  await insert_atom(session, OFF, "community", "Withdrawn item", "Off.", is_active=False, mcp_exposed=False)
  await insert_atom(session, PACK, "vertical", "Not community", "A pack.")
  return People(author, voter, viewer, other, company_a, company_b)


async def _submitted_skill(session: AsyncSession, people: People) -> UUID:
  """The author's instruction, submitted as an analysis."""
  async with as_user(session, people.author, people.company_a):
    skill_id = await insert_skill(
      session, company_id=people.company_a, created_by=people.author, name="Shared", description="Shared instruction", body="Steps."
    )
    await session.execute(
      text("""
        UPDATE company_skills SET share_status = 'submitted', author_handle = 'feedback-author', share_confirmed_at = now(), kind = 'analysis'
        WHERE id = :id
      """),
      {"id": skill_id},
    )
  return skill_id


async def _vote(session: AsyncSession, company_id: UUID, user_id: UUID, vote: bool, atom_id: str = LIVE) -> UUID:
  return await insert_row(session, "community_feedback", atom_id=atom_id, company_id=company_id, user_id=user_id, vote=vote)


async def _scenario(session: AsyncSession) -> tuple[People, UUID]:
  """The SQL's run up to the stats: the item published, the voter's, the viewer's and the other company's votes.
  Returns the people and the voter's feedback row."""
  people = await _people(session)
  skill_id = await _submitted_skill(session, people)
  # The reviewer publishes it (service role in production).
  await session.execute(
    text("UPDATE company_skills SET share_status = 'published', published_atom_id = :atom, reviewed_at = now() WHERE id = :id"),
    {"atom": LIVE, "id": skill_id},
  )

  # A member votes from their company, takes it back and votes again.
  async with as_user(session, people.voter, people.company_a):
    row_id = await _vote(session, people.company_a, people.voter, True)
    await session.execute(text("UPDATE community_feedback SET vote = false WHERE id = :id"), {"id": row_id})
    await session.execute(text("UPDATE community_feedback SET vote = true WHERE id = :id"), {"id": row_id})

  # A viewer may vote too: voting is not a change to the company's books. A row without a vote does not count.
  async with as_user(session, people.viewer, people.company_a):
    await _vote(session, people.company_a, people.viewer, False)
  # Another company's user votes from their own company.
  async with as_user(session, people.other, people.company_b):
    await _vote(session, people.company_b, people.other, True)
  return people, row_id


async def test_the_kind_is_validated(session: AsyncSession) -> None:
  people = await _people(session)
  async with refused(session) as bad_kind:  # Unknown kind was accepted
    await insert_skill(session, company_id=people.company_a, created_by=people.author, name="Bad kind", description="Desc", body="Body", kind="connection")
  assert (bad_kind.sqlstate, bad_kind.constraint) == ("23514", "company_skills_kind_check")


async def test_votes_stay_on_live_community_items_one_per_person(session: AsyncSession) -> None:
  people, row_id = await _scenario(session)
  assert await scalar(session, "SELECT vote FROM community_feedback WHERE id = :id", id=row_id) is True

  async with as_user(session, people.voter, people.company_a):
    async with refused(session) as twice:  # A second row for the same person and item was accepted
      await _vote(session, people.company_a, people.voter, True)
    assert (twice.sqlstate, twice.constraint) == ("23505", "community_feedback_one_per_user")
    async with refused(session, "Only live community items") as withdrawn:  # A withdrawn item was voted on
      await _vote(session, people.company_a, people.voter, True, OFF)
    assert withdrawn.sqlstate == "23514"
    async with refused(session, "Only live community items") as pack:  # A non-community item was voted on
      await _vote(session, people.company_a, people.voter, True, PACK)
    assert pack.sqlstate == "23514"
    async with refused(session, "stays on its item and its person") as moved:  # A vote moved to another item
      await session.execute(text("UPDATE community_feedback SET atom_id = :off WHERE id = :id"), {"off": OFF, "id": row_id})
    assert moved.sqlstate == "42501"

  assert await scalar(session, "SELECT count(*) FROM community_feedback WHERE atom_id = :a AND vote", a=LIVE) == 2
  # Missing feedback audit evidence
  assert await scalar(session, "SELECT count(*) FROM audit_log WHERE table_name = 'community_feedback' AND record_id = :id", id=row_id) > 0


@pytest.mark.needs_stub("api.agent.service.community_item_stats")
async def test_stats_count_votes_across_tenants_for_live_items_only(session: AsyncSession) -> None:
  await _scenario(session)
  rows = {row["atom_id"]: row for row in await community_item_stats(session)}
  stats = rows.get(LIVE)
  assert stats is not None, "The live item has no stats"
  assert stats["votes"] == 2
  assert stats["kind"] == "analysis", "The kind did not reach the stats"
  assert (stats["author"], stats["author_shared"], stats["author_verified"]) == ("feedback-author", 1, True)
  # Stats listed an item that is not a live community item
  assert OFF not in rows and PACK not in rows


@pytest.mark.xfail(strict=True, reason="freeze_company_skill_kind refuses this only for current_user = 'authenticated' (no such role in Fortknox; FOLLOWUPS)")
async def test_a_submitted_kind_is_frozen(session: AsyncSession) -> None:
  people = await _people(session)
  skill_id = await _submitted_skill(session, people)
  async with as_user(session, people.author, people.company_a), refused(session) as changed:  # Submitted kind changed
    await session.execute(text("UPDATE company_skills SET kind = 'rules' WHERE id = :id"), {"id": skill_id})
  assert changed.sqlstate == "42501"
