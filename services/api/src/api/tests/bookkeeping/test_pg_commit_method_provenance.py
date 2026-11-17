"""Port of tests/pg/commit-method-provenance.pg.test.ts (migration 20260618120001_commit_method_agent_provenance):
journal_entries.commit_method accepts 'agent' and 'api_key' beside the older values, rejects anything else, and
exactly one commit_method CHECK exists, under its canonical name."""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import commit_checks, insert_balanced_lines, insert_draft_journal_entry, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def post_with_commit_method(session: AsyncSession, commit_method: str) -> UUID:
  s = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, entry_id)
  # draft -> posted with commit metadata: the same transition the commit RPC makes.
  await session.execute(
    text("UPDATE journal_entries SET status = 'posted', voucher_number = 1, commit_method = :m WHERE id = :id"), {"id": entry_id, "m": commit_method}
  )
  await commit_checks(session)
  return entry_id


class TestCommitMethodAgentProvenanceValues:
  @pytest.mark.parametrize("method", ["agent", "api_key", "user_accept", "bulk_accept"])
  async def test_accepts_commit_method(self, session: AsyncSession, method: str) -> None:
    entry_id = await post_with_commit_method(session, method)
    row = (await session.execute(text("SELECT commit_method, status FROM journal_entries WHERE id = :id"), {"id": entry_id})).mappings().one()
    assert dict(row) == {"commit_method": method, "status": "posted"}

  async def test_rejects_values_outside_the_check_list(self, session: AsyncSession) -> None:
    async with refused(session) as refusal:
      await post_with_commit_method(session, "robot")
    assert refusal.sqlstate == "23514"  # check_violation

  async def test_exactly_one_commit_method_check_constraint_exists_under_the_canonical_name(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(text("SELECT conname FROM pg_constraint WHERE conrelid = 'public.journal_entries'::regclass AND conname LIKE '%commit_method%'"))
    ).scalars()
    assert list(rows) == ["journal_entries_commit_method_check"]
