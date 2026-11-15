"""Port of tests/pg/community-withdraw.pg.test.ts (its scenario is tests/pg/community-withdraw.sql, for migration
20260926172514_community_withdraw_to_private): "Dra tillbaka" returns a published or submitted item to private.

Here:

- kept: the old dead-end 'withdrawn' state is refused (the share_status CHECK; the SQL accepted that or the role
  guard), withdrawing clears the review evidence, hides the published atom at once and marks it for removal
  (hide_withdrawn_community_item) while a bystander atom stays live, a stale sync cannot expose it again
  (keep_community_withdrawal), the author can then edit, share anew and delete it, and Accounted's send-back keeps its
  note and drops any approval;
- strict xfail, expected values kept: the author inserting or clearing a publish notification, and the author's own
  withdrawal clearing an old send-back note. guard_company_skill_change does those only for `current_user =
  'authenticated'`, a role Fortknox does not have (FOLLOWUPS).
"""

from dataclasses import dataclass
from uuid import UUID

import pytest
from api.tests.fixtures.pg import as_user, refused, scalar
from api.tests.integrity.knowledge_rows import company_with_owner, insert_atom, insert_skill, row
from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLE_GATED = pytest.mark.xfail(
  strict=True,
  reason="guard_company_skill_change does this only for current_user = 'authenticated' (no such role in Fortknox; FOLLOWUPS)",
)

WITHDRAW_ATOM = "community/pg-test-withdraw"
BYSTANDER_ATOM = "community/pg-test-bystander"
SKILL_MD = "erp-mafia/accounted-skills/community/{}/SKILL.md"


@dataclass(frozen=True, slots=True)
class Shared:
  owner: UUID
  company_a: UUID
  published_id: UUID
  returned_id: UUID


async def _shared(session: AsyncSession) -> Shared:
  """The author shares two items."""
  owner, company_a = await company_with_owner(session, "Withdraw test A")
  async with as_user(session, owner, company_a):
    published_id = await insert_skill(session, company_id=company_a, created_by=owner, name="Publicerad", description="Desc", body="# Publicerad")
    returned_id = await insert_skill(session, company_id=company_a, created_by=owner, name="Tillbakaskickad", description="Desc", body="# Tillbakaskickad")
    await session.execute(
      text("UPDATE company_skills SET share_status = 'submitted', author_handle = 'withdraw-author', share_confirmed_at = now() WHERE id IN (:a, :b)"),
      {"a": published_id, "b": returned_id},
    )
  return Shared(owner, company_a, published_id, returned_id)


async def _published(session: AsyncSession) -> Shared:
  """Accounted approves and the sync publishes the first: an exposed atom, linked back."""
  shared = await _shared(session)
  await insert_atom(
    session,
    WITHDRAW_ATOM,
    "community",
    "Publicerad",
    "Desc",
    body="# Publicerad",
    body_path=SKILL_MD.format("pg-test-withdraw"),
    trigger_signals={"kind": "workflow", "submission": str(shared.published_id), "approved_sha": "b" * 64},
  )
  await insert_atom(
    session,
    BYSTANDER_ATOM,
    "community",
    "Annan",
    "Desc",
    body="# Annan",
    body_path=SKILL_MD.format("pg-test-bystander"),
    trigger_signals={"kind": "workflow", "approved_sha": "c" * 64},
  )
  await session.execute(
    text("""
      UPDATE company_skills SET share_status = 'published', approved_body_sha = repeat('b', 64), published_atom_id = :atom, reviewed_at = now(),
        review_url = 'https://github.com/erp-mafia/accounted-skills/tree/main/community/pg-test-withdraw', published_notified_at = now()
      WHERE id = :id
    """),
    {"atom": WITHDRAW_ATOM, "id": shared.published_id},
  )
  return shared


def _set(sql: str) -> TextClause:
  return text(f"UPDATE company_skills SET {sql} WHERE id = :id")


async def test_withdraw_a_published_item_and_send_back_another(session: AsyncSession) -> None:
  shared = await _published(session)
  owner, company_a, published_id, returned_id = shared.owner, shared.company_a, shared.published_id, shared.returned_id

  async with as_user(session, owner, company_a):
    # The author cannot use the old dead-end state.
    async with refused(session) as dead_end:  # Author reached the withdrawn state
      await session.execute(_set("share_status = 'withdrawn'"), {"id": published_id})
    assert dead_end.sqlstate in ("42501", "23514")
    # "Dra tillbaka" on the published item: private again, review evidence gone.
    await session.execute(_set("share_status = 'private'"), {"id": published_id})

  r = await row(session, "company_skills", published_id)
  # Withdrawn item kept review evidence
  assert r["share_status"] == "private"
  assert (r["approved_body_sha"], r["published_atom_id"], r["reviewed_at"], r["review_url"], r["published_notified_at"]) == (None,) * 5

  # Its atom stops reaching AIs at once and is marked for removal; the bystander is untouched.
  a = await row(session, "agent_atom_registry", WITHDRAW_ATOM)
  # Withdrawn atom still live
  assert not a["mcp_exposed"] and "approved_sha" not in a["trigger_signals"] and "withdrawn_at" in a["trigger_signals"]
  assert a["trigger_signals"].get("submission") == str(published_id)
  a = await row(session, "agent_atom_registry", BYSTANDER_ATOM)
  # Unrelated atom was hidden
  assert a["mcp_exposed"] and "withdrawn_at" not in a["trigger_signals"]

  # A sync that read the atom before the withdrawal writes its stale copy back: it stays hidden and marked.
  await session.execute(
    text("""
      INSERT INTO agent_atom_registry (id, tier, title, description, body, body_path, trigger_signals, is_active, mcp_exposed)
      VALUES (:id, 'community', 'Publicerad', 'Desc', '# Publicerad', :path,
        jsonb_build_object('kind', 'workflow', 'submission', CAST(:sub AS text), 'approved_sha', repeat('b', 64)), true, true)
      ON CONFLICT (id) DO UPDATE SET trigger_signals = EXCLUDED.trigger_signals, mcp_exposed = EXCLUDED.mcp_exposed
    """),
    {"id": WITHDRAW_ATOM, "path": SKILL_MD.format("pg-test-withdraw"), "sub": str(published_id)},
  )
  a = await row(session, "agent_atom_registry", WITHDRAW_ATOM)
  # A stale sync exposed a withdrawn text again
  assert not a["mcp_exposed"] and "approved_sha" not in a["trigger_signals"] and "withdrawn_at" in a["trigger_signals"]

  # Private again, so the author can edit it, share it anew or delete it.
  async with as_user(session, owner, company_a):
    await session.execute(_set("body = '# Publicerad, ny version'"), {"id": published_id})
    await session.execute(_set("share_status = 'submitted', share_confirmed_at = now()"), {"id": published_id})
    await session.execute(_set("share_status = 'private'"), {"id": published_id})
    await session.execute(text("DELETE FROM company_skills WHERE id = :id"), {"id": published_id})
  # Author could not delete a withdrawn item
  assert await scalar(session, "SELECT count(*) FROM company_skills WHERE id = :id", id=published_id) == 0

  # Accounted sends the second back: its note stays for the author, any approval goes.
  await session.execute(_set("approved_body_sha = repeat('d', 64)"), {"id": returned_id})
  await session.execute(_set("share_status = 'private', review_note = 'Ta bort kundnamnet'"), {"id": returned_id})
  r = await row(session, "company_skills", returned_id)
  # Send-back lost its note or kept its approval
  assert (r["review_note"], r["approved_body_sha"]) == ("Ta bort kundnamnet", None)


@ROLE_GATED
async def test_the_author_cannot_insert_a_publish_notification(session: AsyncSession) -> None:
  shared = await _shared(session)
  async with as_user(session, shared.owner, shared.company_a), refused(session) as forged:  # Author inserted a publish notification
    await session.execute(
      text("""
        INSERT INTO company_skills (company_id, created_by, name, description, body, published_notified_at)
        VALUES (:c, :u, 'Forged', 'Desc', 'Body', now())
      """),
      {"c": shared.company_a, "u": shared.owner},
    )
  assert forged.sqlstate == "42501"


@ROLE_GATED
async def test_the_author_cannot_clear_the_publish_notification(session: AsyncSession) -> None:
  shared = await _published(session)
  async with as_user(session, shared.owner, shared.company_a), refused(session) as cleared:  # Author cleared the publish notification
    await session.execute(_set("published_notified_at = NULL"), {"id": shared.published_id})
  assert cleared.sqlstate == "42501"


@ROLE_GATED
async def test_the_authors_withdrawal_drops_an_old_send_back_note(session: AsyncSession) -> None:
  shared = await _shared(session)
  await session.execute(_set("approved_body_sha = repeat('d', 64)"), {"id": shared.returned_id})
  await session.execute(_set("share_status = 'private', review_note = 'Ta bort kundnamnet'"), {"id": shared.returned_id})
  # Shared again and then withdrawn by the author: the old note no longer applies.
  async with as_user(session, shared.owner, shared.company_a):
    await session.execute(_set("share_status = 'submitted', share_confirmed_at = now()"), {"id": shared.returned_id})
    await session.execute(_set("share_status = 'private'"), {"id": shared.returned_id})
  # Author withdrawal kept an old send-back note
  assert await scalar(session, "SELECT review_note FROM company_skills WHERE id = :id", id=shared.returned_id) is None
