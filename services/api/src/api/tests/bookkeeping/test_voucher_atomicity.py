"""Port of src/lib/bookkeeping/__tests__/voucher-atomicity.test.ts (9 cases): voucher numbers are issued atomically
(next_voucher_number, commit_journal_entry) and a failed commit leaves no burned number and no stuck draft.

The TS mocked supabase.rpc; here the ported RPCs run against the database (api.bookkeeping.journal_rpc), so "the RPC
failed and rolled back" is a real refusal whose savepoint takes the sequence increment with it. Where the TS made the
RPC answer an error the database cannot be asked to produce (an overload ambiguity, a PT409 bank-source conflict, a
cleanup write that throws), the Python test makes the same call raise.

engine.ts at f55bc8614 (bookkeeping.delta.20) renames getNextVoucherNumber to allocateVoucherNumber and reads the
draft's source_type before the RPC, the one read around the commit: the two cases on that read wait for it.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.engine_api05 import entry_row, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines
from api.tests.port_manifest import behind_pin
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# allocateVoucherNumber is getNextVoucherNumber renamed at f55bc8614; bookkeeping.delta.20 renames the port.
allocate_voucher_number: Any = getattr(engine, "allocate_voucher_number", None) or getattr(engine, "get_next_voucher_number", None)
SOURCE_TYPE_HEAD = behind_pin("files", "src/lib/bookkeeping/engine.ts", "commitEntry reads the draft's source_type before the RPC (bookkeeping.delta.20)")


@dataclass
class EntryReads:
  """The SELECTs commit_entry sends against journal_entries itself, before and after the commit RPC; the RPC's own
  statements are not counted."""

  before: list[str] = field(default_factory=list)
  after: list[str] = field(default_factory=list)


async def commit_reading(
  session: AsyncSession, s: Seeded, draft: str, monkeypatch: pytest.MonkeyPatch, rpc: Callable[..., Any] = journal_rpc.commit_journal_entry
) -> tuple[EntryReads, BookkeepingDatabaseError | None]:
  reads = EntryReads()
  sink: list[str] | None = reads.before

  def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    sql = " ".join(statement.split())
    if sink is not None and sql.upper().startswith("SELECT") and re.search(r"\bjournal_entries\b", sql):
      sink.append(sql)

  async def watched(*args: Any) -> Any:
    nonlocal sink
    sink = None
    try:
      return await rpc(*args)
    finally:
      sink = reads.after

  monkeypatch.setattr(journal_rpc, "commit_journal_entry", watched)
  connection = (await session.connection()).sync_connection
  event.listen(connection, "before_cursor_execute", record)
  refused = None
  try:
    await engine.commit_entry(session, s.company_id, s.user_id, draft)
  except BookkeepingDatabaseError as e:
    refused = e
  finally:
    event.remove(connection, "before_cursor_execute", record)
  return reads, refused


def assert_source_type_only(reads: list[str]) -> None:
  assert len(reads) == 1
  assert "source_type" in reads[0]
  assert "journal_entry_lines" not in reads[0]


async def source_changed(*_args: Any) -> Any:
  raise journal_rpc.RpcError("BANK_BOOKING_SOURCE_CHANGED", "PT409")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def balanced_draft(session: AsyncSession, s: Seeded) -> str:
  draft = await insert_draft_journal_entry(session, s)
  await insert_lines(session, draft, (Line("1930", debit_amount=1000), Line("1510", credit_amount=1000)))
  return str(draft)


async def sequence(session: AsyncSession, s: Seeded, series: str = "A") -> int | None:
  return await session.scalar(
    text("SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = :s"),
    {"c": s.company_id, "fp": s.fiscal_period_id, "s": series},
  )


def payment_input(s: Seeded) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-06-15",
    "description": "Payment",
    "source_type": "invoice_paid",
    "lines": [{"account_number": "1930", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "1510", "debit_amount": 0, "credit_amount": 1000}],
  }


class TestVoucherNumberAtomicity:
  async def test_allocate_voucher_number_returns_incrementing_numbers_from_the_rpc(self, session: AsyncSession) -> None:
    s = await seeded(session)
    numbers = [await allocate_voucher_number(session, s.company_id, s.fiscal_period_id, "A") for _ in range(3)]
    assert numbers == [1, 2, 3]

  async def test_allocate_voucher_number_throws_on_rpc_error(self, session: AsyncSession) -> None:
    s = await seeded(session)
    # A company with no attributable user: the RPC refuses.
    with pytest.raises(BookkeepingDatabaseError):
      await allocate_voucher_number(session, "00000000-0000-4000-8000-000000000000", s.fiscal_period_id, "A")

  async def test_commit_entry_rpc_failure_does_not_burn_a_sequence_number(self, session: AsyncSession) -> None:
    s = await seeded(session, "1930", "1510")
    draft = await balanced_draft(session, s)
    # The period closes before the commit: enforce_period_lock refuses the post, the RPC's savepoint rolls back.
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE id = :id"), {"id": s.fiscal_period_id})
    calls: list[tuple[Any, ...]] = []
    real = journal_rpc.commit_journal_entry

    async def spy(*args: Any) -> Any:
      calls.append(args[1:])
      return await real(*args)

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(journal_rpc, "commit_journal_entry", spy)
      with pytest.raises(BookkeepingDatabaseError):
        await engine.commit_entry(session, s.company_id, s.user_id, draft)
    assert calls == [(s.company_id, draft, None, None)]
    assert await sequence(session, s) is None
    assert (await entry_row(session, draft))["status"] == "draft"

  async def test_commit_entry_succeeds_via_the_atomic_rpc_and_returns_the_posted_entry(self, session: AsyncSession) -> None:
    s = await seeded(session, "1930", "1510")
    for _ in range(2):
      await engine.commit_entry(session, s.company_id, s.user_id, await balanced_draft(session, s))
    result = await engine.commit_entry(session, s.company_id, s.user_id, await balanced_draft(session, s))
    assert (result["voucher_number"], result["status"]) == (3, "posted")
    assert [line["account_number"] for line in result["lines"]] == ["1930", "1510"]

  async def test_preserves_a_bank_source_conflict_so_rest_and_mcp_can_request_refreshed_inputs(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, "1930", "1510")
    draft = await balanced_draft(session, s)
    calls: list[Any] = []

    async def conflict(*args: Any) -> Any:
      calls.append(args)
      raise journal_rpc.RpcError("BANK_BOOKING_SOURCE_CHANGED", "PT409")

    monkeypatch.setattr(journal_rpc, "commit_journal_entry", conflict)
    with pytest.raises(BookkeepingDatabaseError) as raised:
      await engine.commit_entry(session, s.company_id, s.user_id, draft)
    assert (raised.value.code, raised.value.pgCode, raised.value.operation) == ("BANK_BOOKING_SOURCE_CHANGED", "PT409", "commit_entry")
    assert len(calls) == 1

  async def test_commit_entry_forwards_the_run_with_actor_scope_to_the_rpc(self, session: AsyncSession) -> None:
    s = await seeded(session, "1930", "1510")
    draft = await balanced_draft(session, s)
    await run_with_actor(CommitActor(type="api_key", label="Claude Desktop"), lambda: engine.commit_entry(session, s.company_id, s.user_id, draft, "api_key"))
    row = await entry_row(session, draft)
    assert (row["commit_method"], row["committed_actor_type"], row["committed_actor_label"]) == ("api_key", "api_key", "Claude Desktop")

  async def test_allocate_voucher_number_draws_from_next_voucher_number_in_the_given_series(self, session: AsyncSession) -> None:
    s = await seeded(session)
    for _ in range(6):
      await allocate_voucher_number(session, s.company_id, s.fiscal_period_id, "B")
    assert await allocate_voucher_number(session, s.company_id, s.fiscal_period_id, "B") == 7
    assert await sequence(session, s, "A") is None


class TestReadsAroundTheCommit:
  async def test_nothing_is_read_after_a_refused_commit(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "1510")
    reads, refused = await commit_reading(session, s, await balanced_draft(session, s), monkeypatch, source_changed)
    assert refused is not None
    assert refused.code == "BANK_BOOKING_SOURCE_CHANGED"
    assert reads.after == []

  @SOURCE_TYPE_HEAD
  async def test_a_refused_commit_read_only_the_source_type_before_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "1510")
    reads, _ = await commit_reading(session, s, await balanced_draft(session, s), monkeypatch, source_changed)
    assert_source_type_only(reads.before)

  @SOURCE_TYPE_HEAD
  async def test_a_commit_reads_the_source_type_then_the_complete_entry(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "1510")
    reads, refused = await commit_reading(session, s, await balanced_draft(session, s), monkeypatch)
    assert refused is None
    assert len(reads.after) > 0
    assert_source_type_only(reads.before)


class TestCreateJournalEntryOrphanDraftCleanup:
  async def test_cancels_the_draft_when_the_commit_rpc_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "1510")

    async def ambiguous(*args: Any) -> Any:
      raise journal_rpc.RpcError("Could not choose the best candidate function")

    monkeypatch.setattr(journal_rpc, "commit_journal_entry", ambiguous)
    with pytest.raises(BookkeepingDatabaseError):
      await engine.create_journal_entry(session, s.company_id, s.user_id, payment_input(s))
    rows = (await session.execute(text("SELECT status FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})).scalars().all()
    # The orphan draft was cancelled with the CAS guard (status = 'draft').
    assert rows == ["cancelled"]

  async def test_surfaces_the_original_commit_error_even_if_the_cleanup_update_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, "1930", "1510")

    async def locked(*args: Any) -> Any:
      raise journal_rpc.RpcError("Period is locked")

    async def network_error(*args: Any, **kwargs: Any) -> Any:
      raise RuntimeError("Network error during rollback")

    monkeypatch.setattr(journal_rpc, "commit_journal_entry", locked)
    monkeypatch.setattr(engine, "_set_status", network_error)
    with pytest.raises(BookkeepingDatabaseError, match="Period is locked"):
      await engine.create_journal_entry(session, s.company_id, s.user_id, payment_input(s))
