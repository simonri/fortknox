"""Port of src/lib/core/bookkeeping/__tests__/voucher-delete-guard.test.ts (bookkeeping.api.17, ported early by
bookkeeping.delta.03): which verifikat delete_last_voucher can never delete (PH 212, crm#1438). The guard mirrors
retain_sie_batch_entry (55000) and retain_sie_undo_reversal (P0001).

The TS queued its supabase reads; the read cases queue `_maybe_single` the same way and record what was read. The
last read case runs the guard's own SQL against real Postgres.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import voucher_delete_guard
from api.bookkeeping.voucher_delete_guard import SIE_DELETE_BLOCK_CODE, is_undone_sie_import, read_sie_delete_block, sie_delete_block_from_db_error
from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Reads:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.queue: list[dict[str, Any] | None] = []
    self.calls: list[tuple[str, str]] = []

    async def fake(_session: Any, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
      table = "sie_imports" if "FROM sie_imports" in sql else "journal_entries"
      self.calls.append((table, params["id"]))
      return self.queue.pop(0) if self.queue else None

    monkeypatch.setattr(voucher_delete_guard, "_maybe_single", fake)

  def tables(self) -> list[str]:
    return [t for t, _ in self.calls]


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
  return Reads(monkeypatch)


class TestReadSieDeleteBlock:
  async def test_blocks_an_sie_imported_verifikat_without_reading_anything(self, reads: Reads) -> None:
    assert await read_sie_delete_block(None, "company-1", {"import_batch_id": "imp-1", "reverses_id": None}) == "sie_batch_entry"  # type: ignore[arg-type]
    assert reads.calls == []

  async def test_leaves_an_ordinary_verifikat_alone_without_reading_anything(self, reads: Reads) -> None:
    assert await read_sie_delete_block(None, "company-1", {"import_batch_id": None, "reverses_id": None}) is None  # type: ignore[arg-type]
    assert reads.calls == []

  @pytest.mark.parametrize(
    "import_state",
    [{"job_state": "undone", "status": "undone"}, {"job_state": "undoing", "status": "completed"}, {"job_state": "completed", "status": "replaced"}],
    ids=["undone", "undoing", "replaced"],
  )
  async def test_blocks_the_storno_of_a_verifikat_whose_sie_import_is_undone(self, reads: Reads, import_state: dict[str, Any]) -> None:
    reads.queue = [{"import_batch_id": "imp-1", "status": "reversed"}, import_state]
    assert await read_sie_delete_block(None, "company-1", {"import_batch_id": None, "reverses_id": "orig-1"}) == "sie_undo_storno"  # type: ignore[arg-type]
    assert reads.calls == [("journal_entries", "orig-1"), ("sie_imports", "imp-1")]

  async def test_leaves_the_storno_of_one_verifikat_of_a_completed_import_deletable(self, reads: Reads) -> None:
    reads.queue = [{"import_batch_id": "imp-1", "status": "reversed"}, {"job_state": "completed", "status": "completed"}]
    assert await read_sie_delete_block(None, "company-1", {"import_batch_id": None, "reverses_id": "orig-1"}) is None  # type: ignore[arg-type]

  async def test_leaves_a_storno_of_an_ordinary_verifikat_deletable_after_one_read(self, reads: Reads) -> None:
    reads.queue = [{"import_batch_id": None, "status": "reversed"}]
    assert await read_sie_delete_block(None, "company-1", {"import_batch_id": None, "reverses_id": "orig-1"}) is None  # type: ignore[arg-type]
    assert "sie_imports" not in reads.tables()

  async def test_uses_the_original_the_caller_already_holds_instead_of_reading_it(self, reads: Reads) -> None:
    reads.queue = [{"job_state": "undone", "status": "undone"}]
    block = await read_sie_delete_block(
      None,  # type: ignore[arg-type]
      "company-1",
      {"import_batch_id": None, "reverses_id": "orig-1"},
      {"import_batch_id": "imp-1", "status": "reversed"},
    )
    assert block == "sie_undo_storno"
    assert "journal_entries" not in reads.tables()

  async def test_does_not_block_when_the_original_is_not_reversed(self, reads: Reads) -> None:
    """The trigger only guards the flip from 'reversed' back to 'posted'."""
    block = await read_sie_delete_block(
      None,  # type: ignore[arg-type]
      "company-1",
      {"import_batch_id": None, "reverses_id": "orig-1"},
      {"import_batch_id": "imp-1", "status": "posted"},
    )
    assert block is None

  async def test_lets_the_rpc_decide_when_the_reads_come_back_empty(self, session: AsyncSession, company: UUID) -> None:
    """The guard's SQL against real Postgres: an original that is not there answers no block."""
    assert await read_sie_delete_block(session, company, {"import_batch_id": None, "reverses_id": str(uuid4())}) is None

  async def test_lets_the_rpc_decide_when_a_read_fails(self, session: AsyncSession, company: UUID) -> None:
    """A read Postgres refuses (here a malformed id, the TS's `{ data: null, error }`) answers no block."""
    assert await read_sie_delete_block(session, company, {"import_batch_id": None, "reverses_id": "orig-1"}) is None


class TestIsUndoneSieImport:
  async def test_matches_retain_sie_undo_reversal(self) -> None:
    assert is_undone_sie_import({"job_state": "completed", "status": "completed"}) is False
    assert is_undone_sie_import({"job_state": "paused", "status": "pending"}) is False
    assert is_undone_sie_import({"job_state": "undone", "status": "replaced"}) is True
    assert is_undone_sie_import({"job_state": None, "status": "undone"}) is True


class TestSieDeleteBlockFromDbError:
  async def test_recognises_both_trigger_refusals_and_nothing_else(self) -> None:
    assert sie_delete_block_from_db_error({"code": "55000", "message": "SIE batch entries cannot be deleted; use batch storno"}) == "sie_batch_entry"
    assert (
      sie_delete_block_from_db_error({"code": "P0001", "message": "Voucher of an undone SIE import cannot be restored; its storno must stay"})
      == "sie_undo_storno"
    )
    assert sie_delete_block_from_db_error({"code": "P0001", "message": "Cannot delete voucher in a locked fiscal period"}) is None
    assert sie_delete_block_from_db_error(None) is None


class TestTheRegisteredRefusals:
  async def test_are_409s_that_say_the_same_as_the_translated_trigger_refusals(self) -> None:
    batch = get_error_entry(SIE_DELETE_BLOCK_CODE["sie_batch_entry"])
    undo = get_error_entry(SIE_DELETE_BLOCK_CODE["sie_undo_storno"])
    assert batch is not None and undo is not None
    assert batch.http_status == 409
    assert undo.http_status == 409
    assert batch.message_sv == get_error_message({"code": "55000", "message": "SIE batch entries cannot be deleted; use batch storno"})
    assert undo.message_sv == get_error_message({"code": "P0001", "message": "Voucher of an undone SIE import cannot be restored; its storno must stay"})
