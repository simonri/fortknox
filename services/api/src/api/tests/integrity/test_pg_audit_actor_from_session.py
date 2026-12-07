"""Port of tests/pg/audit-actor-from-session.pg.test.ts (migration 20261029110000_audit_actor_from_session, issue
#126): the audit row names the person who made the change, not the person who created the row.

  - write_audit_log: an admin who did not create the company_settings row moves the lock date
    (bookkeeping_locked_through); the audit row names the admin.
  - write_sie_header_audit (journal_entries): a member posts a colleague's draft; the COMMIT row names the member, the
    same person journal_entries.committed_by names.
  - a write without a session (Accounted's service role) still falls back to the row's user_id.

Accounted's withUserContext (auth.uid() from the JWT) is as_user(): the app.user_id the kept triggers read through
app.current_user_id(). The commit goes through journal_rpc.commit_journal_entry, the port of the RPC the TS called.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import journal_rpc
from api.tests.fixtures.pg import (
  as_user,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_user,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def audit_actors(session: AsyncSession, table: str, record_id: UUID, action: str) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT action, user_id, actor_id, actor_type FROM audit_log
       WHERE table_name = :t AND record_id = :r AND action = :a
       ORDER BY created_at, id
    """),
    {"t": table, "r": record_id, "a": action},
  )
  return [dict(r) for r in rows.mappings()]


async def company_with_settings(session: AsyncSession) -> tuple[UUID, UUID, UUID, UUID]:
  """A company whose settings row was created by its owner, plus an admin who did not create it."""
  creator_id = await insert_user(session)
  company_id = await insert_company(session, creator_id)
  await insert_company_member(session, company_id, creator_id, "owner")
  admin_id = await insert_user(session)
  await insert_company_member(session, company_id, admin_id, "admin")
  settings_id = await scalar(
    session, "INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) RETURNING id", u=creator_id, c=company_id
  )
  return creator_id, admin_id, company_id, settings_id


class TestAuditActorFromSession:
  async def test_names_the_admin_not_the_settings_row_creator_when_an_admin_moves_the_lock_date(self, session: AsyncSession) -> None:
    creator_id, admin_id, company_id, settings_id = await company_with_settings(session)

    async with as_user(session, admin_id, company_id):
      updated = await session.execute(
        text("UPDATE company_settings SET bookkeeping_locked_through = '2026-03-31' WHERE company_id = :c RETURNING id"), {"c": company_id}
      )
      assert updated.scalars().all() == [settings_id]

    audit = await audit_actors(session, "company_settings", settings_id, "UPDATE")
    assert audit == [{"action": "UPDATE", "user_id": admin_id, "actor_id": admin_id, "actor_type": "user"}]
    assert audit[0]["user_id"] != creator_id
    changed = await session.execute(
      text("""
        SELECT old_state->>'bookkeeping_locked_through' AS old_lock, new_state->>'bookkeeping_locked_through' AS new_lock
          FROM audit_log WHERE table_name = 'company_settings' AND record_id = :r AND action = 'UPDATE'
      """),
      {"r": settings_id},
    )
    assert [dict(r) for r in changed.mappings()] == [{"old_lock": None, "new_lock": "2026-03-31"}]

  async def test_keeps_the_row_user_id_for_a_write_without_a_session(self, session: AsyncSession) -> None:
    creator_id, _, company_id, settings_id = await company_with_settings(session)
    assert await scalar(session, "SELECT app.current_user_id()") is None

    updated = await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = '2026-06-30' WHERE company_id = :c"), {"c": company_id})
    assert updated.rowcount == 1

    assert await audit_actors(session, "company_settings", settings_id, "UPDATE") == [
      {"action": "UPDATE", "user_id": creator_id, "actor_id": creator_id, "actor_type": "user"}
    ]

  async def test_names_the_member_who_posts_a_colleagues_draft_on_the_commit_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    creator_id, company_id = seeded.user_id, seeded.company_id
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_id, 1250)
    member_id = await insert_user(session)
    await insert_company_member(session, company_id, member_id, "member")

    async with as_user(session, member_id, company_id):
      committed = await journal_rpc.commit_journal_entry(session, company_id, entry_id)
      assert committed["voucher_number"] > 0

    entry = (await session.execute(text("SELECT user_id, committed_by FROM journal_entries WHERE id = :e"), {"e": entry_id})).mappings().one()
    # The verifikat still belongs to its creator; the commit is the member's.
    assert dict(entry) == {"user_id": creator_id, "committed_by": member_id}
    assert await audit_actors(session, "journal_entries", entry_id, "COMMIT") == [
      {"action": "COMMIT", "user_id": member_id, "actor_id": member_id, "actor_type": "user"}
    ]
