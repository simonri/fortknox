"""Port of tests/pg/community-publishing.pg.test.ts (its scenario is tests/pg/community-publishing.sql, for migration
20260925164645_community_publishing): sharing an own item, Accounted's send-back with a review note, and the
community_item_stats() of GitHub-only and published items.

Here:

- kept: the author shares, Accounted sends it back (private, with the note), the author edits and shares again;
- needs_stub: the community_item_stats() rows of a GitHub-only atom and of a published submission (a python_service,
  api.agent.service.community_item_stats);
- strict xfail, expected values kept: the author inserting or writing a review note, approving their own text and
  clearing the note. guard_company_skill_change refuses them only for `current_user = 'authenticated'`, a role
  Fortknox does not have (FOLLOWUPS).
"""

from uuid import UUID

import pytest
from api.agent.service import community_item_stats
from api.tests.fixtures.pg import as_user, refused, scalar
from api.tests.integrity.knowledge_rows import company_with_owner, insert_atom, insert_skill
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_GATED = pytest.mark.xfail(
  strict=True,
  reason="guard_company_skill_change refuses this only for current_user = 'authenticated' (no such role in Fortknox; FOLLOWUPS)",
)

SHARE = text("UPDATE company_skills SET share_status = 'submitted', author_handle = 'community-author', share_confirmed_at = now() WHERE id = :id")


async def _owner_item(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  """(owner, company_a, own_id): the author's private analysis."""
  owner, company_a = await company_with_owner(session, "Community test A")
  async with as_user(session, owner, company_a):
    own_id = await insert_skill(
      session, company_id=company_a, created_by=owner, name="Kassalikviditet", description="Likviditet varje månad", body="# Kassalikviditet", kind="analysis"
    )
  return owner, company_a, own_id


async def _sent_back(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  owner, company_a, own_id = await _owner_item(session)
  async with as_user(session, owner, company_a):
    await session.execute(SHARE, {"id": own_id})
  # Accounted sends it back: private again, with the reason.
  await session.execute(text("UPDATE company_skills SET share_status = 'private', review_note = 'Ta bort kundnamnet' WHERE id = :id"), {"id": own_id})
  return owner, company_a, own_id


async def test_share_send_back_edit_and_share_again(session: AsyncSession) -> None:
  owner, company_a, own_id = await _sent_back(session)
  assert await scalar(session, "SELECT review_note FROM company_skills WHERE id = :id", id=own_id) == "Ta bort kundnamnet"
  # The author can edit and share again; the note stays review evidence.
  async with as_user(session, owner, company_a):
    await session.execute(text("UPDATE company_skills SET body = '# Kassalikviditet utan kundnamn' WHERE id = :id"), {"id": own_id})
    await session.execute(text("UPDATE company_skills SET share_status = 'submitted', share_confirmed_at = now() WHERE id = :id"), {"id": own_id})
  row = (await session.execute(text("SELECT share_status, body, review_note FROM company_skills WHERE id = :id"), {"id": own_id})).one()
  assert tuple(row) == ("submitted", "# Kassalikviditet utan kundnamn", "Ta bort kundnamnet")


@pytest.mark.needs_stub("api.agent.service.community_item_stats")
async def test_stats_of_github_only_and_published_items(session: AsyncSession) -> None:
  owner, company_a, own_id = await _sent_back(session)
  async with as_user(session, owner, company_a):
    await session.execute(text("UPDATE company_skills SET share_status = 'submitted', share_confirmed_at = now() WHERE id = :id"), {"id": own_id})

  # A contribution straight from GitHub: no submission, its facts on the atom.
  await insert_atom(
    session,
    "community/pg-test-github",
    "community",
    "Från GitHub",
    "Desc",
    body="# Body",
    body_path="erp-mafia/accounted-skills/community/pg-test-github/SKILL.md",
    trigger_signals={"kind": "rules", "author": "repo-author", "industries": ["e-handel"]},
  )
  stats = {row["atom_id"]: row for row in await community_item_stats(session)}["community/pg-test-github"]
  # GitHub-only item stats wrong
  assert (stats["kind"], stats["author"], stats["industries"], stats["author_shared"]) == ("rules", "repo-author", ["e-handel"], 1)

  # A published submission: its own kind and author win over the atom's.
  await insert_atom(
    session,
    "community/pg-test-shared",
    "community",
    "Kassalikviditet",
    "Desc",
    body="# Body",
    body_path="erp-mafia/accounted-skills/community/pg-test-shared/SKILL.md",
    trigger_signals={"kind": "workflow", "author": "someone-else", "industries": []},
  )
  await session.execute(
    text("UPDATE company_skills SET share_status = 'published', published_atom_id = 'community/pg-test-shared', reviewed_at = now() WHERE id = :id"),
    {"id": own_id},
  )
  stats = {row["atom_id"]: row for row in await community_item_stats(session)}["community/pg-test-shared"]
  # Published submission stats wrong
  assert (stats["kind"], stats["author"], stats["industries"]) == ("analysis", "community-author", [])


@ROLE_GATED
async def test_the_author_cannot_insert_a_review_note(session: AsyncSession) -> None:
  owner, company_a, _ = await _owner_item(session)
  async with as_user(session, owner, company_a), refused(session) as forged:  # Author inserted a review note
    await insert_skill(session, company_id=company_a, created_by=owner, name="Forged", description="Desc", body="Body", review_note="Approved by me")
  assert forged.sqlstate == "42501"


@ROLE_GATED
async def test_the_author_cannot_write_a_review_note(session: AsyncSession) -> None:
  owner, company_a, own_id = await _owner_item(session)
  async with as_user(session, owner, company_a):
    await session.execute(SHARE, {"id": own_id})
    async with refused(session) as wrote:  # Author wrote a review note
      await session.execute(text("UPDATE company_skills SET review_note = 'Looks fine' WHERE id = :id"), {"id": own_id})
  assert wrote.sqlstate == "42501"


@ROLE_GATED
async def test_the_author_cannot_approve_their_own_text(session: AsyncSession) -> None:
  owner, company_a, own_id = await _owner_item(session)
  async with as_user(session, owner, company_a):
    await session.execute(SHARE, {"id": own_id})
    async with refused(session) as approved:  # Author approved their own text
      await session.execute(text("UPDATE company_skills SET approved_body_sha = repeat('a', 64) WHERE id = :id"), {"id": own_id})
  assert approved.sqlstate == "42501"


@ROLE_GATED
async def test_the_author_cannot_clear_the_review_note(session: AsyncSession) -> None:
  owner, company_a, own_id = await _sent_back(session)
  async with as_user(session, owner, company_a), refused(session) as cleared:  # Author cleared the review note
    await session.execute(text("UPDATE company_skills SET review_note = NULL WHERE id = :id"), {"id": own_id})
  assert cleared.sqlstate == "42501"
