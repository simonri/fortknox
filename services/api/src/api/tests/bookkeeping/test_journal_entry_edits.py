"""journal-entry-edits.ts at f55bc8614 on real rows: cancelDraftJournalEntry and setJournalEntryNote's period lock.

Accounted tests them through their callers. The `run` cases of src/lib/operations/__tests__/journal-entries-cancel-draft
.test.ts and the staging gates of mcp-server/__tests__/set-voucher-note.test.ts that these functions decide are here; the
files themselves stay with the operation (agent.api.08) and the MCP tool (mcp.api.04)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_entry_edits import cancel_draft_journal_entry, set_journal_entry_note
from api.bookkeeping.period_status import resolve_period_lock_for_date
from api.bookkeeping.service import CannotCancelNonDraftError
from api.public_v1 import service as public_v1
from api.tests.fixtures.pg import Seeded, insert_document, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DRY_RUN = pytest.mark.parametrize("dry_run", [True, False])


async def check_period_lock(session: AsyncSession, company_id: Any, day: str) -> dict[str, Any]:
  """checkPeriodLock (public_api's, a PortStub until it lands): resolvePeriodLockForDate's verdict in v1's shape."""
  verdict = await resolve_period_lock_for_date(session, company_id, day)
  status = verdict.status
  if status.lookup_failed:
    return {"locked": True, "reason": "lookup_failed"}
  period = {"fiscal_period_id": status.period_id} if status.period_id else {}
  if verdict.layer == "company_lock_date":
    return {"locked": True, "reason": "company_lock_date_covers", **period}
  if status.status in ("closed", "locked"):
    return {"locked": True, "reason": "period_is_closed" if status.status == "closed" else "period_locked_at_set", **period}
  return {"locked": False, **(period or {"reason": "no_fiscal_period"})}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", check_period_lock)


def _ctx(session: AsyncSession, s: Seeded) -> OperationContext:
  return OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=structlog.get_logger("test"))


async def _lock_period(session: AsyncSession, s: Seeded) -> None:
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})


async def _close_period(session: AsyncSession, s: Seeded) -> None:
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": s.fiscal_period_id})


async def _lock_date(session: AsyncSession, s: Seeded, day: date) -> None:
  await session.execute(
    text(
      "INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, :d)"
      + " ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through"
    ),
    {"c": s.company_id, "u": s.user_id, "d": day},
  )


async def _column(session: AsyncSession, column: str, entry_id: UUID) -> Any:
  return (await session.execute(text(f"SELECT {column} FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one()


class TestCancelDraft:
  @DRY_RUN
  async def test_answers_not_found_for_an_entry_outside_this_company(self, session: AsyncSession, dry_run: bool) -> None:
    s = await seed_company(session)
    foreign = await insert_draft_journal_entry(session, await seed_company(session))
    for entry_id in (foreign, uuid4()):
      assert (await cancel_draft_journal_entry(_ctx(session, s), str(entry_id), dry_run=dry_run)).code == "JOURNAL_ENTRY_NOT_FOUND"
    assert await _column(session, "status", foreign) == "draft"

  async def test_a_read_the_database_refuses_is_a_database_error(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), "not-a-uuid")
    assert (outcome.ok, outcome.code) == (False, "BOOKKEEPING_DATABASE_ERROR")

  @DRY_RUN
  async def test_refuses_a_posted_entry_storno_is_its_only_way_out(self, session: AsyncSession, dry_run: bool) -> None:
    s = await seed_company(session)
    posted = await insert_posted_journal_entry(session, s, voucher_number=142)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(posted), dry_run=dry_run)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "CANNOT_CANCEL_NON_DRAFT", {"currentStatus": "posted"})
    assert await _column(session, "status", posted) == "posted"

  @DRY_RUN
  async def test_answers_period_locked_for_a_draft_in_a_locked_period_before_any_write(self, session: AsyncSession, dry_run: bool) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    await _lock_period(session, s)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft), dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "PERIOD_LOCKED")
    assert outcome.details == {"reason": "period_locked_at_set", "fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-06-01"}
    assert await _column(session, "status", draft) == "draft"

  async def test_answers_period_locked_behind_the_company_lock_date_too(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    await _lock_date(session, s, date(2026, 6, 30))
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft), dry_run=True)
    assert (outcome.code, outcome.details["reason"]) == ("PERIOD_LOCKED", "company_lock_date_covers")

  async def test_previews_the_cancel_on_a_dry_run_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft), dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview == {
      "id": str(draft),
      "journal_entry_id": str(draft),
      "voucher_series": "A",
      "entry_date": "2026-06-01",
      "description": "Test entry",
      "source_type": "manual",
      "status": "cancelled",
      "current_status": "draft",
      "would_release_voucher_number": False,
    }
    assert await _column(session, "status", draft) == "draft"

  async def test_cancels_the_draft_and_answers_the_cancelled_header(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft))
    assert outcome.ok and not outcome.dry_run
    assert set(outcome.data) == {
      "id",
      "fiscal_period_id",
      "voucher_series",
      "voucher_number",
      "entry_date",
      "description",
      "status",
      "source_type",
      "source_id",
      "notes",
      "reverses_id",
      "reversed_by_id",
      "correction_of_id",
      "created_at",
      "updated_at",
    }
    assert (outcome.data["id"], outcome.data["status"], outcome.data["voucher_number"]) == (str(draft), "cancelled", 0)
    assert await _column(session, "status", draft) == "cancelled"

  async def test_passes_the_engines_refusal_through_when_the_draft_was_committed_in_between(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)

    async def committed(*_: Any) -> Any:
      raise CannotCancelNonDraftError("posted")

    monkeypatch.setattr(engine, "cancel_draft_entry", committed)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft))
    assert (outcome.ok, outcome.code) == (False, "CANNOT_CANCEL_NON_DRAFT")

  async def test_an_untyped_failure_is_a_database_error_at_the_cancel_step(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)

    async def broken(*_: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(engine, "cancel_draft_entry", broken)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "BOOKKEEPING_DATABASE_ERROR", {"step": "cancel"})

  @DRY_RUN
  async def test_refuses_a_draft_that_holds_documents_and_names_them(self, session: AsyncSession, dry_run: bool) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    docs = {str(await insert_document(session, s, draft)) for _ in range(2)}
    # Only this draft's current-version documents count.
    superseded = await insert_document(session, s, draft)
    await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": superseded})
    await insert_document(session, s, await insert_draft_journal_entry(session, s))

    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft), dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "DRAFT_HAS_DOCUMENTS")
    assert (outcome.details["journal_entry_id"], outcome.details["document_count"]) == (str(draft), 2)
    assert {d["document_id"] for d in outcome.details["documents"]} == docs
    assert {d["file_name"] for d in outcome.details["documents"]} == {"A31_underlag.pdf"}
    assert outcome.message_sv == (
      "Utkastet har 2 bilagor som inte kan flyttas om utkastet makuleras. Radera utkastet i Fortknox i stället (Bokföring ›"
      + " verifikationen › Fler alternativ › Radera utkast): bilagorna finns kvar och kan kopplas till en annan verifikation. Eller"
      + " bokför utkastet."
    )
    assert await _column(session, "status", draft) == "draft"

  async def test_counts_every_document_but_lists_twenty(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    for _ in range(21):
      await insert_document(session, s, draft)
    details = (await cancel_draft_journal_entry(_ctx(session, s), str(draft))).details
    assert (details["document_count"], len(details["documents"])) == (21, 20)

  async def test_speaks_of_one_document_in_the_singular(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    await insert_document(session, s, draft)
    message = (await cancel_draft_journal_entry(_ctx(session, s), str(draft))).message_sv
    assert message is not None
    assert message.startswith("Utkastet har 1 bilaga som inte kan flyttas om")
    assert "bilagan finns kvar och kan" in message

  @DRY_RUN
  async def test_answers_an_already_cancelled_draft_unchanged_even_behind_a_lock(self, session: AsyncSession, dry_run: bool) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    assert (await cancel_draft_journal_entry(_ctx(session, s), str(draft))).ok
    await _lock_period(session, s)
    outcome = await cancel_draft_journal_entry(_ctx(session, s), str(draft), dry_run=dry_run)
    assert outcome.ok and not outcome.dry_run
    assert (outcome.data["id"], outcome.data["status"]) == (str(draft), "cancelled")


class TestNoteBehindALock:
  async def test_previews_the_old_and_the_new_note_with_what_identifies_the_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=42)
    outcome = await set_journal_entry_note(_ctx(session, s), str(entry_id), "Avser Q1-hyran", dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview == {
      "journal_entry_id": str(entry_id),
      "voucher_series": "A",
      "voucher_number": 42,
      "entry_date": "2026-06-01",
      "description": "Test entry",
      "status": "posted",
      "old_notes": None,
      "new_notes": "Avser Q1-hyran",
    }
    assert await _column(session, "notes", entry_id) is None

  @pytest.mark.parametrize(
    ("shut", "status", "sentence"),
    [
      (_close_period, "closed", "Perioden är stängd, anteckningen kan inte ändras."),
      (_lock_period, "locked", "Perioden är låst, anteckningen kan inte ändras."),
    ],
  )
  async def test_refuses_the_preview_in_the_entrys_own_shut_period(self, session: AsyncSession, shut: Any, status: str, sentence: str) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await shut(session, s)
    outcome = await set_journal_entry_note(_ctx(session, s), str(entry_id), "Dubbelbokför inte", dry_run=True)
    assert (outcome.ok, outcome.code, outcome.message_sv) == (False, "JOURNAL_ENTRY_NOTE_PERIOD_LOCKED", sentence)
    assert outcome.details == {"period_status": status, "fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-06-01"}

  @pytest.mark.parametrize("shut", [_close_period, _lock_period])
  async def test_puts_the_triggers_refusal_in_the_notes_words(self, session: AsyncSession, shut: Any) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await shut(session, s)
    outcome = await set_journal_entry_note(_ctx(session, s), str(entry_id), "Dubbelbokför inte")
    assert (outcome.ok, outcome.code) == (False, "JOURNAL_ENTRY_NOTE_PERIOD_LOCKED")
    assert outcome.message_sv == "Perioden är stängd eller låst, anteckningen kan inte ändras."
    assert outcome.details == {"journal_entry_id": str(entry_id)}
    assert await _column(session, "notes", entry_id) is None

  async def test_writes_a_note_behind_the_company_lock_date(self, session: AsyncSession) -> None:
    # Its trigger fires on entry_date only.
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    await _lock_date(session, s, date(2026, 6, 30))
    assert (await set_journal_entry_note(_ctx(session, s), str(entry_id), "Hej", dry_run=True)).ok
    assert (await set_journal_entry_note(_ctx(session, s), str(entry_id), "Hej")).ok
    assert await _column(session, "notes", entry_id) == "Hej"
