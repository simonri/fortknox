"""The integrity and audit triggers that stay in SQL (PLAN.md section 4.1 steps 3, 5, 6), tested directly.

Accounted had no pg test of its own for these core guards (the migration-017 enforcement functions); the ported
pg tests next to this file cover the later additions. Each class names the trigger functions it pins.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.common.db import DBContext, sanctioned, set_session_context
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  entry_status,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_document,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  post,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

IMMUTABLE = "Committed entries are immutable per Bokforingslagen"


async def _line_ids(session: AsyncSession, entry_id: UUID) -> list[UUID]:
  rows = await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"), {"id": entry_id})
  return list(rows.scalars())


class TestJournalEntryImmutability:
  """enforce_journal_entry_immutability and enforce_journal_entry_line_immutability, and the gnubok.allow_* flags
  that open their sanctioned paths."""

  async def test_a_journal_entry_cannot_be_deleted(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    draft_id = await insert_draft_journal_entry(session, seeded)
    posted_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    for entry_id in (draft_id, posted_id):
      async with refused(session, "Cannot delete journal entries .* Use cancelled status instead"):
        await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})

  async def test_allow_delete_opens_the_teardown_path(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with sanctioned(session, "gnubok.allow_delete"):
      await session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = :id"), {"id": entry_id})
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE id = :id", id=entry_id) == 0

  async def test_a_draft_stays_editable(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_id)
    await session.execute(text("UPDATE journal_entries SET description = 'Ändrad' WHERE id = :id"), {"id": entry_id})
    line_id = (await _line_ids(session, entry_id))[0]
    await session.execute(text("UPDATE journal_entry_lines SET line_description = 'Ändrad' WHERE id = :id"), {"id": line_id})
    await session.execute(text("DELETE FROM journal_entry_lines WHERE id = :id"), {"id": line_id})
    assert await entry_status(session, entry_id) == ("draft", 1)

  @pytest.mark.parametrize(
    "assignment",
    ["description = 'tampered'", "entry_date = '2026-06-02'", "voucher_number = 99", "source_type = 'system'", "status = 'draft'"],
  )
  async def test_a_posted_entry_cannot_be_modified(self, session: AsyncSession, assignment: str) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with refused(session, IMMUTABLE):
      await session.execute(text(f"UPDATE journal_entries SET {assignment} WHERE id = :id"), {"id": entry_id})

  async def test_a_posted_entry_takes_a_notes_annotation(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await session.execute(text("UPDATE journal_entries SET notes = 'Kontrollerad' WHERE id = :id"), {"id": entry_id})
    assert await scalar(session, "SELECT notes FROM journal_entries WHERE id = :id", id=entry_id) == "Kontrollerad"

  async def test_allow_metadata_rattelse_corrects_description_and_date_only(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    async with sanctioned(session, "gnubok.allow_metadata_rattelse"):
      await session.execute(text("UPDATE journal_entries SET description = 'Rättad', entry_date = '2026-06-03' WHERE id = :id"), {"id": entry_id})
    row = (await session.execute(text("SELECT description, entry_date FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    assert tuple(row) == ("Rättad", date(2026, 6, 3))
    async with refused(session, IMMUTABLE):
      async with sanctioned(session, "gnubok.allow_metadata_rattelse"):
        await session.execute(text("UPDATE journal_entries SET description = 'Igen', voucher_series = 'B' WHERE id = :id"), {"id": entry_id})

  async def test_a_reversal_moves_the_status_only(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    storno_id = await insert_posted_journal_entry(
      session, seeded, voucher_number=2, source_type="storno", reverses_id=entry_id, lines=(Line("1930", credit_amount=1000), Line("3001", debit_amount=1000))
    )
    async with refused(session, "Cannot modify fields of a posted entry during reversal"):
      await session.execute(
        text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s, description = 'x' WHERE id = :id"), {"s": storno_id, "id": entry_id}
      )
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno_id, "id": entry_id})
    assert await entry_status(session, entry_id) == ("reversed", 2)

  async def test_only_allow_delete_un_reverses_an_entry(self, session: AsyncSession) -> None:
    """delete_last_voucher removes a storno and flips its original back to posted."""
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    storno_id = await insert_posted_journal_entry(
      session, seeded, voucher_number=2, source_type="storno", reverses_id=entry_id, lines=(Line("1930", credit_amount=1000), Line("3001", debit_amount=1000))
    )
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno_id, "id": entry_id})
    async with refused(session, IMMUTABLE):
      await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
    async with sanctioned(session, "gnubok.allow_delete"):
      await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
    assert await entry_status(session, entry_id) == ("posted", 2)

  async def test_the_lines_of_a_posted_entry_cannot_be_changed_or_deleted(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    line_id = (await _line_ids(session, entry_id))[0]
    async with refused(session, "Cannot UPDATE lines of a posted journal entry"):
      await session.execute(text("UPDATE journal_entry_lines SET account_number = '1920' WHERE id = :id"), {"id": line_id})
    async with refused(session, "Cannot DELETE lines of a posted journal entry"):
      await session.execute(text("DELETE FROM journal_entry_lines WHERE id = :id"), {"id": line_id})

  async def test_allow_line_rattelse_strikes_a_posted_line(self, session: AsyncSession) -> None:
    """correct_entry_lines_inline (BFL 5 kap. 5 §) deletes the struck line; an UPDATE stays refused."""
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    first, second = await _line_ids(session, entry_id)
    async with refused(session, "Cannot UPDATE lines of a posted journal entry"):
      async with sanctioned(session, "gnubok.allow_line_rattelse"):
        await session.execute(text("UPDATE journal_entry_lines SET account_number = '1920' WHERE id = :id"), {"id": first})
    async with sanctioned(session, "gnubok.allow_line_rattelse"):
      await session.execute(text("DELETE FROM journal_entry_lines WHERE id = :id"), {"id": first})
    assert await _line_ids(session, entry_id) == [second]

  async def test_allow_dimension_retag_changes_the_dimensions_of_a_posted_line_only(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    line_id = (await _line_ids(session, entry_id))[0]
    async with sanctioned(session, "gnubok.allow_dimension_retag"):
      await session.execute(text("""UPDATE journal_entry_lines SET dimensions = '{"1": "100"}' WHERE id = :id"""), {"id": line_id})
    assert await scalar(session, "SELECT dimensions->>'1' FROM journal_entry_lines WHERE id = :id", id=line_id) == "100"
    async with refused(session, "Cannot UPDATE lines of a posted journal entry"):
      async with sanctioned(session, "gnubok.allow_dimension_retag"):
        await session.execute(text("""UPDATE journal_entry_lines SET dimensions = '{"1": "200"}', account_number = '1920' WHERE id = :id"""), {"id": line_id})

  async def test_the_lines_of_a_cancelled_entry_cannot_be_changed(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_id)
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": entry_id})
    line_id = (await _line_ids(session, entry_id))[0]
    async with refused(session, "Cannot UPDATE lines of a cancelled journal entry"):
      await session.execute(text("UPDATE journal_entry_lines SET debit_amount = 5 WHERE id = :id"), {"id": line_id})


class TestPeriodLock:
  """enforce_period_lock: no journal entry is written into a closed or locked fiscal period."""

  @pytest.mark.parametrize("lock", ["is_closed = true, closed_at = now()", "locked_at = now()"])
  async def test_refuses_a_new_entry_in_a_closed_or_locked_period(self, session: AsyncSession, lock: str) -> None:
    seeded = await seed_company(session)
    await session.execute(text(f"UPDATE fiscal_periods SET {lock} WHERE id = :id"), {"id": seeded.fiscal_period_id})
    async with refused(session, 'Cannot write to locked/closed fiscal period "2026"'):
      await insert_draft_journal_entry(session, seeded)

  async def test_refuses_editing_or_posting_a_draft_once_its_period_is_locked(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    await insert_balanced_lines(session, entry_id)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": seeded.fiscal_period_id})
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(text("UPDATE journal_entries SET description = 'Ändrad' WHERE id = :id"), {"id": entry_id})
    async with refused(session, "locked/closed fiscal period"):
      await session.execute(text("UPDATE journal_entries SET status = 'posted', voucher_number = 1 WHERE id = :id"), {"id": entry_id})

  async def test_an_open_period_takes_entries(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    assert await entry_status(session, entry_id) == ("posted", 2)


class TestCompanyLockDate:
  """enforce_company_lock_date: company_settings.bookkeeping_locked_through closes every date up to and including it."""

  async def _lock_through(self, session: AsyncSession, seeded: Seeded, through: date) -> None:
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, entity_type, bookkeeping_locked_through) VALUES (:c, :u, 'aktiebolag', :d)"),
      {"c": seeded.company_id, "u": seeded.user_id, "d": through},
    )

  async def test_refuses_an_entry_dated_on_or_before_the_lock_date(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await self._lock_through(session, seeded, date(2026, 6, 30))
    for entry_date in (date(2026, 6, 30), date(2026, 1, 15)):
      async with refused(session, f"Bokföringen är låst t.o.m. 2026-06-30. Kan inte skapa verifikation med datum {entry_date}."):
        await insert_draft_journal_entry(session, seeded, entry_date=entry_date)

  async def test_accepts_an_entry_dated_after_the_lock_date(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await self._lock_through(session, seeded, date(2026, 6, 30))
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1, entry_date=date(2026, 7, 1))
    assert await entry_status(session, entry_id) == ("posted", 2)

  async def test_refuses_moving_a_draft_behind_the_lock_date(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await self._lock_through(session, seeded, date(2026, 6, 30))
    entry_id = await insert_draft_journal_entry(session, seeded, entry_date=date(2026, 7, 1))
    async with refused(session, "Bokföringen är låst t.o.m. 2026-06-30"):
      await session.execute(text("UPDATE journal_entries SET entry_date = '2026-06-01' WHERE id = :id"), {"id": entry_id})


class TestBalanceOnPost:
  """check_journal_entry_balance behind the DEFERRABLE INITIALLY DEFERRED constraint triggers check_balance_on_post
  and check_balance_on_posted_insert: checked at COMMIT (commit_checks() here), not at the statement."""

  async def test_refuses_posting_an_unbalanced_entry(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded, voucher_number=1)
    await insert_lines(session, entry_id, (Line("1930", debit_amount=1000), Line("3001", credit_amount=999)))
    async with refused(session, f"Journal entry {entry_id} is not balanced: debit=1000 credit=999"):
      await post(session, entry_id)

  async def test_refuses_posting_an_entry_with_a_zero_total(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded, voucher_number=1)
    async with refused(session, f"Journal entry {entry_id} has zero total"):
      await post(session, entry_id)

  async def test_refuses_an_entry_inserted_as_posted_without_lines(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = uuid4()
    async with refused(session, f"Journal entry {entry_id} has zero total"):
      await session.execute(
        text("""
          INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
          VALUES (:id, :u, :c, :fp, 1, 'A', '2026-06-01', 'Direkt', 'manual', 'posted')
        """),
        {"id": entry_id, "u": seeded.user_id, "c": seeded.company_id, "fp": seeded.fiscal_period_id},
      )
      await commit_checks(session)

  async def test_the_check_waits_for_the_commit(self, session: AsyncSession) -> None:
    """The status flip itself succeeds; the transaction is refused at COMMIT. This is what lets the engine write
    the header, then the lines, then post, in any order inside one transaction."""
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded, voucher_number=1)
    async with refused(session, "is not balanced"):
      await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
      await insert_lines(session, entry_id, (Line("1930", debit_amount=1000),))
      assert await scalar(session, "SELECT status FROM journal_entries WHERE id = :id", id=entry_id) == "posted"
      await commit_checks(session)

  async def test_rounds_to_ore_before_comparing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(
      session, seeded, voucher_number=1, lines=(Line("1930", debit_amount="100.004"), Line("3001", credit_amount="100.00"))
    )
    assert await entry_status(session, entry_id) == ("posted", 2)


class TestVoucherNumberUniqueness:
  """uq_journal_entries_voucher_number: one entry per (company, fiscal period, series, number above zero)."""

  async def test_refuses_a_second_entry_with_the_same_voucher_number(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_journal_entry(session, seeded, voucher_number=7)
    async with refused(session) as refusal:
      await insert_posted_journal_entry(session, seeded, voucher_number=7)
    assert (refusal.sqlstate, refusal.constraint) == ("23505", "uq_journal_entries_voucher_number")

  async def test_the_number_is_unique_per_series_and_drafts_share_the_placeholder(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_posted_journal_entry(session, seeded, voucher_number=7, voucher_series="A")
    await insert_posted_journal_entry(session, seeded, voucher_number=7, voucher_series="B")
    # voucher_number 0 is the draft placeholder the engine overwrites on commit: any number of drafts hold it.
    await insert_draft_journal_entry(session, seeded)
    await insert_draft_journal_entry(session, seeded)
    count = "SELECT count(*) FROM journal_entries WHERE company_id = :c"
    assert await scalar(session, count, c=seeded.company_id) == 4

  async def test_another_company_has_numbers_of_its_own(self, session: AsyncSession) -> None:
    first, second = await seed_company(session), await seed_company(session)
    await insert_posted_journal_entry(session, first, voucher_number=1)
    await insert_posted_journal_entry(session, second, voucher_number=1)


class TestRetention:
  """BFL 7 kap.: journal entries and their underlag are kept until fiscal_periods.retention_expires_at."""

  async def test_refuses_deleting_a_journal_entry_within_the_retention_period(self, session: AsyncSession) -> None:
    """enforce_journal_entry_immutability refuses every delete first; enforce_retention_journal_entries is the
    second wall behind it, so this disables the first for the test's own transaction to reach it."""
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER enforce_journal_entry_immutability"))
    async with refused(session, r"Cannot delete journal entry within 7-year retention period \(expires 2034-01-01\)"):
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})
    # Once the period has expired the entry may go.
    await session.execute(text("ALTER TABLE fiscal_periods DISABLE TRIGGER zz_set_bfl_retention_expiry"))
    await session.execute(text("ALTER TABLE fiscal_periods DISABLE TRIGGER calculate_retention_expiry"))
    await session.execute(text("UPDATE fiscal_periods SET retention_expires_at = '2020-01-01' WHERE id = :id"), {"id": seeded.fiscal_period_id})
    assert (await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})).rowcount == 1

  async def test_refuses_deleting_the_underlag_of_an_entry_within_the_retention_period(self, session: AsyncSession) -> None:
    """block_document_deletion: underlag of a cancelled entry is kept for the period's retention too."""
    seeded = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, seeded)
    document_id = await insert_document(session, seeded, entry_id)
    await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": entry_id})
    async with refused(session, r"Cannot delete document within 7-year retention period \(expires 2034-01-01\)"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})


class TestDocumentDeletionBlock:
  """block_document_deletion: the underlag of a booked verifikat is never deleted (Bokföringslagen)."""

  @pytest.mark.parametrize("status", ["posted", "reversed"])
  async def test_refuses_deleting_a_document_linked_to_a_booked_entry(self, session: AsyncSession, status: str) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    document_id = await insert_document(session, seeded, entry_id)
    if status == "reversed":
      storno_id = await insert_posted_journal_entry(
        session, seeded, voucher_number=2, source_type="storno", reverses_id=entry_id, lines=(Line("1930", credit_amount=1000), Line("3001", debit_amount=1000))
      )
      await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno_id, "id": entry_id})
    async with refused(session, f"Cannot delete document linked to a {status} journal entry \\(Bokföringslagen\\)"):
      await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})

  async def test_an_unlinked_document_can_be_deleted(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    document_id = await insert_document(session, seeded, None)
    assert (await session.execute(text("DELETE FROM document_attachments WHERE id = :id"), {"id": document_id})).rowcount == 1


class TestDocumentImmutability:
  """enforce_document_journal_entry_immutability and enforce_document_metadata_immutability: the underlag of a
  booked verifikat keeps its link and metadata (BFL 5 kap. 6 §, 7 kap.), but for the narrow
  gnubok.allow_correction_relink and gnubok.allow_supersede paths."""

  async def _booked_document(self, session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    return seeded, entry_id, await insert_document(session, seeded, entry_id)

  async def test_the_link_cannot_be_cleared_or_re_pointed(self, session: AsyncSession) -> None:
    seeded, _, document_id = await self._booked_document(session)
    other_id = await insert_posted_journal_entry(session, seeded, voucher_number=2)
    for target in (None, other_id):
      async with refused(session, "BFL_DOCUMENT_IMMUTABILITY: cannot clear or change journal_entry_id"):
        await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id"), {"je": target, "id": document_id})

  async def test_allow_correction_relink_moves_the_link_to_the_correction_but_never_clears_it(self, session: AsyncSession) -> None:
    seeded, _, document_id = await self._booked_document(session)
    correction_id = await insert_posted_journal_entry(session, seeded, voucher_number=2)
    async with refused(session, "BFL_DOCUMENT_IMMUTABILITY: cannot clear or change journal_entry_id"):
      async with sanctioned(session, "gnubok.allow_correction_relink"):
        await session.execute(text("UPDATE document_attachments SET journal_entry_id = NULL WHERE id = :id"), {"id": document_id})
    async with sanctioned(session, "gnubok.allow_correction_relink"):
      await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id"), {"je": correction_id, "id": document_id})
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :id", id=document_id) == correction_id

  @pytest.mark.xfail(
    strict=True,
    reason="Accounted's bug, ported as-is (docs/port/FOLLOWUPS.md): on a connection that never set gnubok.allow_supersede, "
    + "current_setting() is NULL, NOT NULL is NULL, and the guard lets the flip through",
  )
  async def test_without_allow_supersede_the_current_version_cannot_be_flipped(self, session: AsyncSession) -> None:
    _, _, document_id = await self._booked_document(session)
    async with refused(session, "Cannot modify is_current_version of document linked to a posted journal entry without supersede GUC"):
      await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": document_id})

  async def test_allow_supersede_flips_the_current_version_only(self, session: AsyncSession) -> None:
    _, _, document_id = await self._booked_document(session)
    flip = text("UPDATE document_attachments SET is_current_version = :v WHERE id = :id")
    async with refused(session, "Cannot modify metadata or journal entry link of document linked to a posted journal entry"):
      async with sanctioned(session, "gnubok.allow_supersede"):
        await session.execute(
          text("UPDATE document_attachments SET is_current_version = false, sha256_hash = :h WHERE id = :id"), {"h": "0" * 64, "id": document_id}
        )
    async with sanctioned(session, "gnubok.allow_supersede"):
      await session.execute(flip, {"v": False, "id": document_id})
    assert await scalar(session, "SELECT is_current_version FROM document_attachments WHERE id = :id", id=document_id) is False
    # sanctioned() leaves the flag at '' rather than unset, so here the guard does fire.
    async with refused(session, "Cannot modify is_current_version of document linked to a posted journal entry without supersede GUC"):
      await session.execute(flip, {"v": True, "id": document_id})


class TestAuditLogImmutability:
  """audit_log_immutable: audit rows are never updated, and deleted only by sandbox teardown, for sandbox companies."""

  async def _audit_row(self, session: AsyncSession, company_id: UUID) -> UUID:
    return await scalar(
      session,
      "INSERT INTO audit_log (company_id, action, table_name, record_id) VALUES (:c, 'SECURITY_EVENT', 'companies', :c) RETURNING id",
      c=company_id,
    )

  async def _company(self, session: AsyncSession, *, sandbox: bool) -> UUID:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', :s)"),
      {"c": company_id, "u": user_id, "s": sandbox},
    )
    return company_id

  async def test_refuses_updates_and_deletes(self, session: AsyncSession) -> None:
    row_id = await self._audit_row(session, await self._company(session, sandbox=False))
    async with refused(session, "Audit log entries cannot be modified or deleted"):
      await session.execute(text("UPDATE audit_log SET description = 'x' WHERE id = :id"), {"id": row_id})
    async with refused(session, "Audit log entries cannot be modified or deleted"):
      await session.execute(text("DELETE FROM audit_log WHERE id = :id"), {"id": row_id})

  async def test_sandbox_teardown_deletes_only_a_sandbox_companys_rows(self, session: AsyncSession) -> None:
    sandbox_row = await self._audit_row(session, await self._company(session, sandbox=True))
    real_row = await self._audit_row(session, await self._company(session, sandbox=False))
    async with refused(session, "Audit log entries cannot be modified or deleted"):
      async with sanctioned(session, "gnubok.sandbox_cleanup"):
        await session.execute(text("DELETE FROM audit_log WHERE id = :id"), {"id": real_row})
    async with refused(session, "Audit log entries cannot be modified or deleted"):
      async with sanctioned(session, "gnubok.sandbox_cleanup"):
        await session.execute(text("UPDATE audit_log SET description = 'x' WHERE id = :id"), {"id": sandbox_row})
    async with sanctioned(session, "gnubok.sandbox_cleanup"):
      assert (await session.execute(text("DELETE FROM audit_log WHERE id = :id"), {"id": sandbox_row})).rowcount == 1


class TestWriteAuditLog:
  """write_audit_log: who did it comes from the row, else from the app.* session context the request set."""

  async def _rule(self, session: AsyncSession, company_id: UUID, user_id: UUID | None) -> UUID:
    return await scalar(
      session,
      """
      INSERT INTO mapping_rules (user_id, company_id, rule_name, rule_type, debit_account, credit_account)
      VALUES (:u, :c, 'Hyra', 'merchant_name', '5010', '1930') RETURNING id
      """,
      u=user_id,
      c=company_id,
    )

  async def _audit(self, session: AsyncSession, table: str, record_id: UUID) -> list[tuple]:
    rows = await session.execute(
      text("SELECT action, user_id, actor_id, actor_type, actor_label FROM audit_log WHERE table_name = :t AND record_id = :r ORDER BY created_at, ctid"),
      {"t": table, "r": record_id},
    )
    return [tuple(r) for r in rows]

  @pytest.mark.parametrize(("actor_type", "label"), [("api_key", "CI-nyckel"), ("mcp_oauth", "Claude"), ("cron", "nightly"), ("agent_chat", None)])
  async def test_records_the_actor_type_and_label_of_the_session(self, session: AsyncSession, actor_type: str, label: str | None) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await set_session_context(session, DBContext(user_id=user_id, company_id=company_id, actor_type=actor_type, actor_label=label))  # type: ignore[arg-type]
    rule_id = await self._rule(session, company_id, user_id)
    assert await self._audit(session, "mapping_rules", rule_id) == [("INSERT", user_id, user_id, actor_type, label)]

  async def test_an_unset_actor_type_is_recorded_as_user(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    rule_id = await self._rule(session, company_id, user_id)
    assert await self._audit(session, "mapping_rules", rule_id) == [("INSERT", user_id, user_id, "user", None)]

  async def test_the_row_user_wins_over_the_session_user(self, session: AsyncSession) -> None:
    owner, colleague = await insert_user(session), await insert_user(session)
    company_id = await insert_company(session, owner)
    async with as_user(session, colleague, company_id):
      rule_id = await self._rule(session, company_id, owner)
    assert await self._audit(session, "mapping_rules", rule_id) == [("INSERT", owner, owner, "user", None)]

  async def test_a_row_without_a_user_falls_back_to_the_session_user(self, session: AsyncSession) -> None:
    owner, colleague = await insert_user(session), await insert_user(session)
    company_id = await insert_company(session, owner)
    await set_session_context(session, DBContext(user_id=colleague, company_id=company_id, actor_type="system", actor_label="import"))
    rule_id = await self._rule(session, company_id, None)
    assert await self._audit(session, "mapping_rules", rule_id) == [("INSERT", colleague, colleague, "system", "import")]

  async def test_names_the_bookkeeping_events(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=3)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": seeded.fiscal_period_id})
    commit = await session.execute(
      text("SELECT action, description FROM audit_log WHERE table_name = 'journal_entries' AND record_id = :r AND action = 'COMMIT'"), {"r": entry_id}
    )
    assert [tuple(r) for r in commit] == [("COMMIT", "Committed journal entry A3")]
    lock = await session.execute(
      text("SELECT action, description FROM audit_log WHERE table_name = 'fiscal_periods' AND record_id = :r AND action <> 'INSERT'"),
      {"r": seeded.fiscal_period_id},
    )
    assert [tuple(r) for r in lock] == [("LOCK_PERIOD", 'Locked fiscal period "2026"')]

  async def test_sandbox_teardown_writes_no_audit_rows(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    async with sanctioned(session, "gnubok.sandbox_cleanup"):
      rule_id = await self._rule(session, company_id, user_id)
    assert await self._audit(session, "mapping_rules", rule_id) == []


class TestTeamMembershipSync:
  """sync_team_member_to_companies and remove_team_member_from_companies: a team's members are members of the
  team's companies (source 'team'); team owner/admin becomes company admin, never company owner."""

  async def _team_company(self, session: AsyncSession, *, archived: bool = False) -> tuple[UUID, UUID]:
    owner = await insert_user(session)
    team_id = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrån', :u, 'byra') RETURNING id", u=owner)
    company_id = await insert_company(session, owner, team_id=team_id)
    await insert_company_member(session, company_id, owner, "owner")
    if archived:
      await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :id"), {"id": company_id})
    return team_id, company_id

  async def _membership(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> tuple | None:
    row = (
      await session.execute(text("SELECT role, source FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})
    ).one_or_none()
    return None if row is None else tuple(row)

  @pytest.mark.parametrize(("team_role", "company_role"), [("owner", "admin"), ("admin", "admin"), ("member", "member")])
  async def test_a_new_team_member_joins_the_teams_companies(self, session: AsyncSession, team_role: str, company_role: str) -> None:
    team_id, company_id = await self._team_company(session)
    user_id = await insert_user(session)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": team_id, "u": user_id, "r": team_role})
    assert await self._membership(session, company_id, user_id) == (company_role, "team")

  async def test_an_archived_company_is_not_joined(self, session: AsyncSession) -> None:
    team_id, company_id = await self._team_company(session, archived=True)
    user_id = await insert_user(session)
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team_id, "u": user_id})
    assert await self._membership(session, company_id, user_id) is None

  async def test_leaving_the_team_removes_the_team_memberships_and_keeps_direct_ones(self, session: AsyncSession) -> None:
    team_id, team_company = await self._team_company(session)
    direct_company = await insert_company(session, await insert_user(session), team_id=team_id)
    user_id = await insert_user(session)
    await session.execute(
      text("INSERT INTO company_members (company_id, user_id, role, source) VALUES (:c, :u, 'member', 'direct')"), {"c": direct_company, "u": user_id}
    )
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'admin')"), {"t": team_id, "u": user_id})
    assert await self._membership(session, team_company, user_id) == ("admin", "team")
    assert await self._membership(session, direct_company, user_id) == ("member", "direct")

    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user_id})
    assert await self._membership(session, team_company, user_id) is None
    assert await self._membership(session, direct_company, user_id) == ("member", "direct")
