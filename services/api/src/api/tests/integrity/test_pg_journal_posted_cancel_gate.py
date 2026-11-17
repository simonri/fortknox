"""Port of tests/pg/journal-posted-cancel-gate.pg.test.ts: posted -> cancelled is gated (guard_posted_cancel), the
lines of a once-posted cancelled entry are retained (guard_posted_entry_line_delete), and committed_by is stamped
once (stamp_journal_entry_committed_by).

Accounted's "authenticated writer" is a session with a user context here, and its service role and superuser are
a session with none (or a system actor). The cancel_orphaned_entry block (TestCancelOrphanedEntry) calls the
ported Python RPC api.bookkeeping.journal_rpc.cancel_orphaned_entry directly: a signed-in caller is a session with
a user context, the trusted backend one without, passing p_user_id. Its "not executable by anon" case asserts that
no SQL function of that name is left (no anon role, the RPC is Python: PLAN 4.1 steps 4 and 5).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError, cancel_orphaned_entry, next_voucher_number
from api.common.db import DBContext, sanctioned, set_session_context
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  entry_status,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  post,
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


async def _cancel_as_trusted(session: AsyncSession, seeded: Seeded, entry_id: UUID) -> None:
  """Accounted's cancelAsTrusted: the sanctioned door, cancel_orphaned_entry for a trusted caller acting as the user."""
  result = await cancel_orphaned_entry(session, seeded.company_id, entry_id, seeded.user_id)
  assert result["cancelled"] is True


class TestPostedToCancelledGate:
  async def test_refuses_a_company_writer_cancelling_an_ordinary_posted_verifikat(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with as_user(session, seeded.user_id, seeded.company_id):
      # The entry is visible to the writer, so the refusal comes from the gate, not a filtered zero-row update.
      visible = await session.execute(text("SELECT 1 FROM journal_entries WHERE id = :id AND company_id = :c"), {"id": entry_id, "c": seeded.company_id})
      assert len(visible.all()) == 1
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
    await _cancel_as_trusted(session, seeded, entry_id)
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
    await _cancel_as_trusted(session, seeded, entry_id)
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


# ── cancel_orphaned_entry: the sanctioned cleanup door (api.bookkeeping.journal_rpc, ported early by bookkeeping.api.01) ──
#
# Accounted's withUserContext is a session with a user context (the end-user branch: that user is the actor); its
# trusted superuser/service-role caller is a session with none, acting as p_user_id.


async def _join_team(session: AsyncSession, seeded: Seeded, user_id: UUID, role: str) -> None:
  team_id = await scalar(session, "SELECT team_id FROM companies WHERE id = :c", c=seeded.company_id)
  if team_id is None:
    team_id = await scalar(session, "INSERT INTO teams (name, created_by) VALUES ('Team', :u) RETURNING id", u=seeded.user_id)
    await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": seeded.company_id})
  await session.execute(
    text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r) ON CONFLICT (team_id, user_id) DO UPDATE SET role = EXCLUDED.role"),
    {"t": team_id, "u": user_id, "r": role},
  )


async def _lines(session: AsyncSession, entry_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id = :id", id=entry_id)


class TestCancelOrphanedEntry:
  async def test_cancels_a_fresh_orphan_reversal_for_its_creator_and_keeps_its_lines(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    original = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    storno = await insert_posted_journal_entry(session, seeded, voucher_number=2, source_type="storno", reverses_id=original)
    async with as_user(session, seeded.user_id, seeded.company_id):
      result = await cancel_orphaned_entry(session, seeded.company_id, storno)
    assert result == {"cancelled": True, "previous_status": "posted", "voucher_series": "A", "voucher_number": 2, "gap_recorded": False}
    assert (await entry_status(session, storno))[0] == "cancelled"
    assert await _lines(session, storno) == 2

  async def test_cancels_a_payment_orphan_and_writes_its_gap_explanation(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    await _join_team(session, seeded, seeded.user_id, "owner")
    payment = await insert_posted_journal_entry(session, seeded, voucher_number=5, source_type="supplier_invoice_paid")
    note = "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd"
    async with as_user(session, seeded.user_id, seeded.company_id):
      result = await cancel_orphaned_entry(session, seeded.company_id, payment, None, note)
    assert (result["cancelled"], result["previous_status"], result["gap_recorded"], result["voucher_number"]) == (True, "posted", True, 5)
    gaps = (
      await session.execute(
        text("SELECT user_id, voucher_series, gap_start, gap_end, explanation FROM voucher_gap_explanations WHERE company_id = :c"), {"c": seeded.company_id}
      )
    ).all()
    assert [tuple(g) for g in gaps] == [(seeded.user_id, "A", 5, 5, note)]

  async def test_cancels_for_a_writer_who_may_not_author_gap_explanations_but_skips_the_note(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "member")
    await _join_team(session, seeded, colleague, "member")
    payment = await insert_posted_journal_entry(session, seeded, voucher_number=5, user_id=colleague, source_type="supplier_invoice_paid")
    async with as_user(session, colleague, seeded.company_id):
      result = await cancel_orphaned_entry(session, seeded.company_id, payment, None, "Fritext från en skribent")
    assert (result["cancelled"], result["gap_recorded"]) == (True, False)
    assert result["previous_status"] == "posted"
    assert (await entry_status(session, payment))[0] == "cancelled"
    assert await scalar(session, "SELECT count(*) FROM voucher_gap_explanations WHERE company_id = :c", c=seeded.company_id) == 0

  async def test_keeps_an_existing_explanation_and_reports_gap_recorded_false(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    payment = await insert_posted_journal_entry(session, seeded, voucher_number=5, source_type="supplier_invoice_paid")
    await session.execute(
      text("""
        INSERT INTO voucher_gap_explanations (company_id, user_id, fiscal_period_id, voucher_series, gap_start, gap_end, explanation)
        VALUES (:c, :u, :fp, 'A', 5, 5, 'Manuell förklaring')
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "fp": seeded.fiscal_period_id},
    )
    result = await cancel_orphaned_entry(session, seeded.company_id, payment, seeded.user_id, "Automatiskt makulerad: test")
    assert (result["cancelled"], result["previous_status"], result["gap_recorded"]) == (True, "posted", False)
    rows = await session.execute(text("SELECT explanation FROM voucher_gap_explanations WHERE company_id = :c"), {"c": seeded.company_id})
    assert rows.scalars().all() == ["Manuell förklaring"]
    assert await entry_status(session, payment) == ("cancelled", 2)

  async def test_works_for_a_backend_caller_acting_as_p_user_id_and_refuses_one_without_an_actor(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    with pytest.raises(RpcError, match="p_user_id is required") as raised:
      await cancel_orphaned_entry(session, seeded.company_id, entry)
    assert raised.value.sqlstate == "22023"
    result = await cancel_orphaned_entry(session, seeded.company_id, entry, seeded.user_id)
    assert (result["cancelled"], result["previous_status"]) == (True, "posted")
    assert await entry_status(session, entry) == ("cancelled", 2)

  async def test_is_never_stricter_than_commit_journal_entry_for_a_former_members_orphan(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    # A former member's orphan is cleanable by the backend: no membership is required of p_user_id.
    former = await insert_user(session)
    orphan = await insert_posted_journal_entry(session, seeded, voucher_number=1, user_id=former)
    former_result = await cancel_orphaned_entry(session, seeded.company_id, orphan, former)
    assert (former_result["cancelled"], former_result["previous_status"]) == (True, "posted")

  async def test_resets_the_sanctioned_flag_before_returning(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    orphan = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    ordinary = await insert_posted_journal_entry(session, seeded, voucher_number=2)
    async with as_user(session, seeded.user_id, seeded.company_id):
      await cancel_orphaned_entry(session, seeded.company_id, orphan)
      async with refused(session, "Cannot cancel a posted journal entry") as refusal:
        await session.execute(CANCEL, {"id": ordinary})
      assert refusal.sqlstate == "42501"
    assert await entry_status(session, ordinary) == ("posted", 2)

  async def test_ignores_a_p_user_id_passed_by_a_signed_in_caller(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "member")
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with as_user(session, colleague, seeded.company_id):
      with pytest.raises(RpcError, match="not created by the acting user") as raised:
        await cancel_orphaned_entry(session, seeded.company_id, entry, seeded.user_id)
    assert raised.value.sqlstate == "42501"
    assert await entry_status(session, entry) == ("posted", 2)

  async def test_refuses_another_users_entry_even_for_a_trusted_caller(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "member")
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    with pytest.raises(RpcError, match="not created by the acting user") as raised:
      await cancel_orphaned_entry(session, seeded.company_id, entry, colleague)
    assert raised.value.sqlstate == "42501"
    assert await entry_status(session, entry) == ("posted", 2)

  async def test_refuses_the_creator_of_an_entry_a_colleague_posted(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "member")
    draft = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, draft)
    async with as_user(session, colleague, seeded.company_id):
      committed_by = await scalar(session, "UPDATE journal_entries SET status = 'posted' WHERE id = :id RETURNING committed_by", id=draft)
    assert committed_by == colleague
    async with as_user(session, seeded.user_id, seeded.company_id):
      with pytest.raises(RpcError, match="not posted by the acting user") as raised:
        await cancel_orphaned_entry(session, seeded.company_id, draft)
    assert raised.value.sqlstate == "42501"
    # A trusted backend acting for the creator is refused the same way.
    with pytest.raises(RpcError, match="not posted by the acting user"):
      await cancel_orphaned_entry(session, seeded.company_id, draft, seeded.user_id)
    assert (await entry_status(session, draft))[0] == "posted"

  async def test_refuses_an_entry_posted_more_than_15_minutes_ago(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    # Posted by a trusted writer (no user context) with committed_at preset an hour back: set_committed_at keeps it.
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1, committed_at=hour_ago)
    assert await scalar(session, "SELECT committed_at FROM journal_entries WHERE id = :id", id=entry) == hour_ago
    with pytest.raises(RpcError, match="not posted within the last 15 minutes") as raised:
      await cancel_orphaned_entry(session, seeded.company_id, entry, seeded.user_id)
    assert raised.value.sqlstate == "55000"
    assert await entry_status(session, entry) == ("posted", 2)

  async def test_refuses_an_entry_a_live_verifikat_references(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    original = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    storno = await insert_posted_journal_entry(session, seeded, voucher_number=2, source_type="storno", reverses_id=original)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": original})
    # The original points at the storno (an ambiguous CAS error that did land): the consistent pair stays.
    with pytest.raises(RpcError, match="referenced by another verifikat"):
      await cancel_orphaned_entry(session, seeded.company_id, storno, seeded.user_id)
    assert await entry_status(session, storno) == ("posted", 2)

  async def test_refuses_an_entry_that_a_live_correction_references(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    correction = await insert_draft_journal_entry(session, seeded, voucher_number=2, source_type="correction")
    await session.execute(text("UPDATE journal_entries SET correction_of_id = :e WHERE id = :id"), {"e": entry, "id": correction})
    await insert_balanced_lines(session, correction)
    await post(session, correction)
    with pytest.raises(RpcError, match="referenced by another verifikat"):
      await cancel_orphaned_entry(session, seeded.company_id, entry, seeded.user_id)
    assert await entry_status(session, entry) == ("posted", 2)

  async def test_cancels_a_storno_the_user_posted_in_the_engines_own_signed_in_shape(self, session: AsyncSession) -> None:
    # reverseEntry and correctEntry post with a direct UPDATE under the user's session, not through
    # commit_journal_entry. set_committed_at must stamp committed_at on that path, or the 15-minute check would strand
    # every such orphan posted and double-counted.
    seeded = await _seed(session)
    # Outside the sequence range the user draws from below.
    original = await insert_posted_journal_entry(session, seeded, voucher_number=100)
    async with as_user(session, seeded.user_id, seeded.company_id):
      number = await next_voucher_number(session, seeded.company_id, seeded.fiscal_period_id, "A")
      storno = await scalar(
        session,
        """
        INSERT INTO journal_entries
          (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, reverses_id, status)
        VALUES (:u, :c, :fp, :n, 'A', DATE '2026-06-01', 'Makulering: Testverifikat', 'storno', :rev, 'draft')
        RETURNING id
        """,
        u=seeded.user_id,
        c=seeded.company_id,
        fp=seeded.fiscal_period_id,
        n=number,
        rev=original,
      )
      await insert_lines(session, storno, (Line("3001", debit_amount=1000), Line("1930", credit_amount=1000)))
      posted = (await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id RETURNING status, committed_at"), {"id": storno})).one()
      assert posted.status == "posted"
      assert posted.committed_at is not None
      await commit_checks(session)
      # The CAS on the original was lost: clean up as the same user.
      result = await cancel_orphaned_entry(session, seeded.company_id, storno)
      assert (result["cancelled"], result["previous_status"]) == (True, "posted")
      assert await entry_status(session, storno) == ("cancelled", 2)
    assert await entry_status(session, original) == ("posted", 2)

  async def test_is_not_a_database_function_anyone_can_execute(self, session: AsyncSession) -> None:
    # Accounted revoked EXECUTE from anon. Fortknox has no anon role and the RPC is a Python service (PLAN 4.1 steps 4
    # and 5): no SQL function is left for any database caller to execute.
    assert await scalar(session, "SELECT to_regprocedure('public.cancel_orphaned_entry(uuid, uuid, uuid, text)')") is None
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = 'cancel_orphaned_entry'") == 0

  async def test_refuses_in_a_locked_period_and_behind_the_lock_date(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2026-06-30')"),
      {"c": seeded.company_id, "u": seeded.user_id},
    )
    with pytest.raises(RpcError, match="bookkeeping is locked through 2026-06-30"):
      await cancel_orphaned_entry(session, seeded.company_id, entry, seeded.user_id)
    assert await entry_status(session, entry) == ("posted", 2)
    await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = NULL WHERE company_id = :c"), {"c": seeded.company_id})
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": seeded.fiscal_period_id})
    with pytest.raises(RpcError, match="is closed or locked"):
      await cancel_orphaned_entry(session, seeded.company_id, entry, seeded.user_id)
    assert await entry_status(session, entry) == ("posted", 2)

  async def test_refuses_a_viewer_a_stranger_and_an_entry_of_another_company(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    viewer = await insert_user(session)
    await insert_company_member(session, seeded.company_id, viewer, "viewer")
    async with as_user(session, viewer, seeded.company_id):
      with pytest.raises(RpcError, match="no write access") as raised:
        await cancel_orphaned_entry(session, seeded.company_id, entry)
    assert raised.value.sqlstate == "42501"
    # The stranger is a member of a company of its own, not of this one.
    other = await seed_company(session)
    await set_active_company(session, other.user_id, other.company_id)
    async with as_user(session, other.user_id, other.company_id):
      with pytest.raises(RpcError, match="no write access") as raised:
        await cancel_orphaned_entry(session, seeded.company_id, entry)
    assert raised.value.sqlstate == "42501"
    # Own company id, foreign entry id: not found, never cancelled.
    async with as_user(session, other.user_id, other.company_id):
      with pytest.raises(RpcError, match="not found in company") as missing:
        await cancel_orphaned_entry(session, other.company_id, entry)
    assert missing.value.sqlstate == "P0002"
    assert await entry_status(session, entry) == ("posted", 2)

  async def test_cancels_a_draft_as_it_is_and_is_idempotent_on_a_cancelled_entry(self, session: AsyncSession) -> None:
    seeded = await _seed(session)
    draft = await insert_draft_journal_entry(session, seeded)
    first = await cancel_orphaned_entry(session, seeded.company_id, draft, seeded.user_id, "ignored for drafts")
    assert first == {"cancelled": True, "previous_status": "draft", "gap_recorded": False}
    again = await cancel_orphaned_entry(session, seeded.company_id, draft, seeded.user_id)
    assert again == {"cancelled": False, "previous_status": "cancelled", "gap_recorded": False}
    assert await scalar(session, "SELECT count(*) FROM voucher_gap_explanations WHERE company_id = :c", c=seeded.company_id) == 0
