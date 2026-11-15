"""Port of tests/pg/journal-posted-cancel-gate.pg.test.ts: posted -> cancelled is gated (guard_posted_cancel), the
lines of a once-posted cancelled entry are retained (guard_posted_entry_line_delete), and committed_by is stamped
once (stamp_journal_entry_committed_by).

Accounted's "authenticated writer" is a session with a user context here, and its service role and superuser are
a session with none (or a system actor). The cancel_orphaned_entry block (18 cases) tests that RPC, which is
python_service and moves with its port; where these tests needed an entry it had cancelled, the
gnubok.allow_posted_cancel flag it sets stands in for it.
"""

from uuid import UUID

import pytest
from api.common.db import DBContext, sanctioned, set_session_context
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  entry_status,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
  set_active_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CANCEL = text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id")
DELETE_LINES = text("DELETE FROM journal_entry_lines WHERE journal_entry_id = :id")


async def _seed(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await set_active_company(session, seeded.user_id, seeded.company_id)
  return seeded


async def _cancel_sanctioned(session: AsyncSession, entry_id: UUID) -> None:
  async with sanctioned(session, "gnubok.allow_posted_cancel"):
    await session.execute(CANCEL, {"id": entry_id})


class TestPostedToCancelledGate:
  async def test_refuses_a_company_writer_cancelling_an_ordinary_posted_verifikat(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with as_user(session, seeded.user_id, seeded.company_id):
      async with refused(session, "Cannot cancel a posted journal entry") as refusal:
        await session.execute(CANCEL, {"id": entry_id})
      assert refusal.sqlstate == "42501"
      # Cancelling together with another field change stays refused too: the full-row lock fires first.
      async with refused(session, "Cannot modify fields of a posted entry during cancellation|Cannot cancel a posted journal entry"):
        await session.execute(text("UPDATE journal_entries SET status = 'cancelled', description = 'tampered' WHERE id = :id"), {"id": entry_id})
    assert await entry_status(session, entry_id) == ("posted", 2)

  async def test_refuses_the_direct_cancel_with_no_user_context_too(self, session: AsyncSession) -> None:
    """Accounted: for service_role and the superuser. Here: a system actor, and no context at all."""
    seeded = await _seed(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await set_session_context(session, DBContext(actor_type="system", actor_label="test"))
    async with refused(session, "Cannot cancel a posted journal entry"):
      await session.execute(CANCEL, {"id": entry_id})
    await set_session_context(session, DBContext())
    async with refused(session, "Cannot cancel a posted journal entry"):
      await session.execute(CANCEL, {"id": entry_id})
    assert await entry_status(session, entry_id) == ("posted", 2)

  async def test_keeps_the_full_row_field_lock_even_when_the_sanctioned_flag_is_set(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with refused(session, "Cannot modify fields of a posted entry during cancellation"):
      async with sanctioned(session, "gnubok.allow_posted_cancel"):
        await session.execute(text("UPDATE journal_entries SET status = 'cancelled', description = 'tampered' WHERE id = :id"), {"id": entry_id})

  async def test_leaves_draft_to_cancelled_open_to_a_writer_and_the_cancelled_draft_lines_deletable(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    draft_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, draft_id)
    async with as_user(session, seeded.user_id, seeded.company_id):
      cancel = await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id AND status = 'draft'"), {"id": draft_id})
      assert cancel.rowcount == 1
      deleted = await session.execute(DELETE_LINES, {"id": draft_id})
      assert deleted.rowcount == 2


class TestLineRetentionOnCancelledOncePostedEntries:
  async def test_refuses_deleting_the_lines_of_a_cancelled_verifikat_that_was_posted(self, session: AsyncSession) -> None:
    """For a writer, and for a session with no user (Accounted: the superuser)."""
    seeded = await _seed(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await _cancel_sanctioned(session, entry_id)
    assert await entry_status(session, entry_id) == ("cancelled", 2)

    async with as_user(session, seeded.user_id, seeded.company_id):
      async with refused(session, "retained accounting records") as refusal:
        await session.execute(DELETE_LINES, {"id": entry_id})
      assert refusal.sqlstate == "42501"
    async with refused(session, "retained accounting records"):
      await session.execute(DELETE_LINES, {"id": entry_id})
    assert await entry_status(session, entry_id) == ("cancelled", 2)

  async def test_still_lets_the_allow_delete_teardown_paths_remove_the_entry_and_its_lines(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await _cancel_sanctioned(session, entry_id)
    async with sanctioned(session, "gnubok.allow_delete"):
      assert (await session.execute(DELETE_LINES, {"id": entry_id})).rowcount == 2
      assert (await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})).rowcount == 1


class TestCommittedByStamp:
  async def test_stamps_committed_by_only_on_draft_to_posted_and_freezes_it_afterwards(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "member")
    await set_active_company(session, colleague, seeded.company_id)

    # A preset on a draft insert is discarded.
    draft_id = await insert_draft_journal_entry(session, seeded, description="Utkast", committed_by=colleague)
    assert await scalar(session, "SELECT committed_by FROM journal_entries WHERE id = :id", id=draft_id) is None

    # A backend post with no user context acts for the entry's user.
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    committed_by = "SELECT committed_by FROM journal_entries WHERE id = :id"
    assert await scalar(session, committed_by, id=entry_id) == seeded.user_id

    # A committed entry's committed_by cannot be rewritten: the whole-row immutability lock refuses it next to a
    # notes change...
    async with as_user(session, colleague, seeded.company_id):
      async with refused(session, "immutable"):
        await session.execute(text("UPDATE journal_entries SET notes = 'anteckning', committed_by = :c WHERE id = :id"), {"c": colleague, "id": entry_id})
    assert await scalar(session, committed_by, id=entry_id) == seeded.user_id

    # ...and the stamp trigger discards it on the column-enumerated posted -> reversed transition.
    storno_id = await insert_posted_journal_entry(session, seeded, voucher_number=2, source_type="storno", reverses_id=entry_id)
    await session.execute(
      text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s, committed_by = :c WHERE id = :id"),
      {"s": storno_id, "c": colleague, "id": entry_id},
    )
    assert await scalar(session, committed_by, id=entry_id) == seeded.user_id
