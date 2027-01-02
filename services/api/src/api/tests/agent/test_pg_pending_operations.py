"""Ports of seven of Accounted's tests/pg/pending-operations-*.pg.test.ts: batch-id (4), committing-recovery (6), failed-partial
(7), ignore-transaction (2), op-type-audit (5), recurring-schedule (4) and update-invoice (1). What the dispatcher and the recovery
sweep rely on in pending_operations: the shared batch id, the closed lists of statuses and types, the claim, and the triggers that
freeze a resolved operation (BFL 7 kap.)."""

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service
from api.agent.risk_tiers import OPERATION_RISK_TIERS, PENDING_OPERATION_TYPES
from api.operations.registry import ALL_OPERATIONS
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.rows import pending_operation
from api.tests.fixtures.pg import Seeded, constraint_definition, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CLAIM = "UPDATE pending_operations SET status = 'committing' WHERE id = :id AND status = 'pending' RETURNING id"
TYPE_CHECK = "pending_operations_operation_type_check"
STAGED_TYPES = [operation.mcp.stage.pending_type for operation in ALL_OPERATIONS if operation.mcp and operation.mcp.stage]
TERMINAL = ("committed", "rejected", "failed_partial", "unknown")


async def operation(session: AsyncSession, tenant: Seeded, status: str = "pending", **values: Any) -> str:
  if status in TERMINAL:
    values.setdefault("resolved_at", datetime.now(UTC))
  return await pending_operation(session, tenant, None, status=status, **values)


async def read(session: AsyncSession, operation_id: str, column: str) -> Any:
  return await scalar(session, f"SELECT {column} FROM pending_operations WHERE id = :id", id=operation_id)


class TestBatchId:
  async def test_is_a_nullable_uuid(self, session: AsyncSession) -> None:
    column = await session.execute(
      text("SELECT data_type, is_nullable FROM information_schema.columns WHERE table_name = 'pending_operations' AND column_name = 'batch_id'")
    )
    assert [tuple(row) for row in column] == [("uuid", "YES")]

  async def test_its_index_covers_only_rows_with_a_batch_and_is_not_unique(self, session: AsyncSession) -> None:
    definition = await scalar(
      session, "SELECT indexdef FROM pg_indexes WHERE tablename = 'pending_operations' AND indexname = 'idx_pending_operations_batch_id'"
    )
    assert re.search(r"\(batch_id\) WHERE \(?batch_id IS NOT NULL\)?", definition)
    assert "UNIQUE" not in definition

  async def test_operations_of_two_companies_share_one(self, session: AsyncSession) -> None:
    companies, batch_id = [await seed_company(session) for _ in range(2)], uuid4()
    staged = {(UUID(str(await operation(session, company, batch_id=batch_id))), company.company_id) for company in companies}
    rows = await session.execute(text("SELECT id, company_id FROM pending_operations WHERE batch_id = :b"), {"b": batch_id})
    assert {tuple(row) for row in rows} == staged
    assert len(staged) == 2

  async def test_every_other_staging_leaves_it_null(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await read(session, await operation(session, tenant, operation_type="lock_period"), "batch_id") is None


class TestCommittingRecovery:
  OLD = timedelta(minutes=20)

  async def sweep(self, session: AsyncSession) -> tuple[int, int, int]:
    summary = await service.recover_stuck_committing_operations(session)
    return summary["scanned"], summary["committed"], summary["unknown"]

  async def test_takes_only_committing_rows_past_the_threshold(self, session: AsyncSession, tenant: Seeded) -> None:
    old = datetime.now(UTC) - self.OLD
    stale = await operation(session, tenant, "committing", updated_at=old)
    # An executor may still be running behind a fresh claim.
    fresh = await operation(session, tenant, "committing", updated_at=datetime.now(UTC) - timedelta(minutes=5))
    others = {status: await operation(session, tenant, status, updated_at=old) for status in ("pending", "committed", "rejected")}
    assert await self.sweep(session) == (1, 0, 1)
    assert await read(session, stale, "status") == "unknown"
    assert await read(session, fresh, "status") == "committing"
    assert {status: await read(session, id_, "status") for status, id_ in others.items()} == {status: status for status in others}

  async def test_the_claim_stamps_updated_at_which_the_threshold_counts_from(self, session: AsyncSession, tenant: Seeded) -> None:
    before = datetime.now(UTC) - timedelta(hours=1)
    id_ = await operation(session, tenant, updated_at=before)
    assert await scalar(session, CLAIM, id=id_)
    assert await read(session, id_, "updated_at") > before + timedelta(minutes=50)

  async def test_finalizes_a_stuck_row_to_committed_on_evidence(self, world: CommitWorld) -> None:
    row = await world.transaction(journal_entry_id=await world.voucher(("5410", 100, 0), ("1930", 0, 100)))
    id_ = await operation(world.session, world.tenant, "committing", params={"transaction_id": row}, updated_at=datetime.now(UTC) - self.OLD)
    assert await self.sweep(world.session) == (1, 1, 0)
    assert await read(world.session, id_, "status") == "committed"
    assert await read(world.session, id_, "resolved_at") is not None
    result = await read(world.session, id_, "result_data")
    assert result["recovered"] is True
    assert (result["recovery"]["reason"], result["recovery"]["evidence"]) == ("stuck_committing", "transaction_booked")

  async def test_finalizes_one_without_evidence_to_unknown_and_freezes_it(self, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await operation(session, tenant, "committing", operation_type="create_customer", updated_at=datetime.now(UTC) - self.OLD)
    assert await self.sweep(session) == (1, 0, 1)
    assert await read(session, id_, "status") == "unknown"
    assert await read(session, id_, "resolved_at") is not None
    result = await read(session, id_, "result_data")
    assert (result["outcome_unknown"], result["reason"], result["recovery"]["evidence"]) == (True, "stuck_committing", None)
    # Never opened again for a replay, never deleted.
    async with refused(session, match="terminal state unknown and cannot be modified"):
      await session.execute(text("UPDATE pending_operations SET status = 'pending' WHERE id = :id"), {"id": id_})
    async with refused(session, match="terminal state unknown and cannot be deleted"):
      await session.execute(text("DELETE FROM pending_operations WHERE id = :id"), {"id": id_})

  async def test_a_terminal_row_matches_no_guarded_write_and_refuses_any_other(self, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await operation(session, tenant, "committed", updated_at=datetime.now(UTC) - self.OLD)
    guarded = "UPDATE pending_operations SET status = 'rejected', resolved_at = now(), result_data = '{}' WHERE id = :id AND status = 'committing' RETURNING id"
    assert await scalar(session, guarded, id=id_) is None
    async with refused(session, match="terminal state"):
      await session.execute(text("""UPDATE pending_operations SET result_data = '{"x": 1}' WHERE id = :id"""), {"id": id_})
    assert await read(session, id_, "status") == "committed"

  async def test_is_transaction_booked_tells_a_booked_row_from_an_open_one(self, world: CommitWorld) -> None:
    booked = await world.transaction(1000, journal_entry_id=await world.voucher(("1930", 1000, 0), ("3001", 0, 1000)))
    open_ = await world.transaction()
    assert [await scalar(world.session, "SELECT public.is_transaction_booked(:t)", t=row) for row in (booked, open_)] == [True, False]


class TestFailedPartial:
  """A later step failed after something irreversible was posted (a storno, a credit note): terminal, never committed again."""

  async def refuses_edit(self, session: AsyncSession, operation_id: str, change: str = "title = 'tampered'") -> None:
    async with refused(session, match="terminal state"):
      await session.execute(text(f"UPDATE pending_operations SET {change} WHERE id = :id"), {"id": operation_id})

  async def test_is_a_status_and_keeps_the_posted_ids(self, session: AsyncSession, tenant: Seeded) -> None:
    posted = {"reversal_journal_entry_id": "00000000-0000-0000-0000-000000000001"}
    id_ = await operation(session, tenant, "failed_partial", result_data={"error": "payment JE failed after storno", "posted_ids": posted})
    assert await read(session, id_, "status") == "failed_partial"
    assert (await read(session, id_, "result_data"))["posted_ids"] == posted

  async def test_an_unknown_status_is_refused(self, session: AsyncSession, tenant: Seeded) -> None:
    async with refused(session) as refusal:
      await operation(session, tenant, "failed")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "pending_operations_status_check")

  async def test_a_claimed_operation_may_end_there(self, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await operation(session, tenant, "committing")
    await session.execute(
      text("""
        UPDATE pending_operations SET status = 'failed_partial', resolved_at = now(),
               result_data = '{"error": "second step failed", "posted_ids": {"credit_note_id": "cn-1"}}' WHERE id = :id
      """),
      {"id": id_},
    )
    assert await read(session, id_, "status") == "failed_partial"

  async def test_it_can_not_be_changed(self, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await operation(session, tenant, "failed_partial")
    await self.refuses_edit(session, id_)
    await self.refuses_edit(session, id_, "status = 'pending'")

  async def test_it_can_not_be_deleted(self, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await operation(session, tenant, "failed_partial")
    async with refused(session, match="terminal state"):
      await session.execute(text("DELETE FROM pending_operations WHERE id = :id"), {"id": id_})

  async def test_the_claim_never_picks_it_up(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await scalar(session, CLAIM, id=await operation(session, tenant, "failed_partial")) is None

  async def test_committed_and_rejected_stay_frozen(self, session: AsyncSession, tenant: Seeded) -> None:
    for status in ("committed", "rejected"):
      await self.refuses_edit(session, await operation(session, tenant, status))


class TestOperationTypes:
  """A type the code can stage and the CHECK does not hold fails on every real call, while its dry run previews clean."""

  async def test_ignore_transaction_is_one(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await operation(session, tenant, operation_type="ignore_transaction")

  async def test_the_list_stays_closed(self, session: AsyncSession, tenant: Seeded) -> None:
    async with refused(session) as refusal:
      await operation(session, tenant, operation_type="no_such_operation")
    assert refusal.sqlstate == "23514"

  async def test_the_operations_still_name_what_they_stage(self) -> None:
    # A floor: far fewer means STAGED_TYPES no longer finds the bindings, not that operations were removed.
    assert len(STAGED_TYPES) >= 40
    assert len(set(STAGED_TYPES)) >= 40

  async def test_every_type_staged_or_tiered_can_be_inserted(self, session: AsyncSession, tenant: Seeded) -> None:
    rejected = []
    for operation_type in sorted({*STAGED_TYPES, *OPERATION_RISK_TIERS}):
      try:
        async with session.begin_nested():
          await operation(session, tenant, operation_type=operation_type)
      except DBAPIError as error:
        rejected.append(f"{operation_type}: {error.orig}")
    assert rejected == [], f"add them to {TYPE_CHECK} in a new migration"

  async def test_the_check_holds_every_pending_operation_type(self, session: AsyncSession) -> None:
    assert len(PENDING_OPERATION_TYPES) >= 150
    definition, _ = await constraint_definition(session, "pending_operations", TYPE_CHECK)
    allowed = set(re.findall(r"'([a-z0-9_]+)'::text", definition))
    # Added in parallel upstream: a list rebuilt from a stale copy drops them first.
    assert {"cancel_draft_entry", "mark_agi_period_filed", "open_collection_case", "collection_case_action"} <= set(PENDING_OPERATION_TYPES)
    assert set(PENDING_OPERATION_TYPES) - allowed == set(), "a later migration rebuilt the list from a stale copy"

  @pytest.mark.parametrize(
    "operation_type",
    [
      # Each shipped once without the CHECK, or sat in a list a later migration rebuilt.
      "link_document_to_voucher",
      "post_kontantmetod_cutoff",
      "create_recurring_schedule",
      "update_recurring_schedule",
      "update_invoice",
    ],
  )
  async def test_accepts(self, session: AsyncSession, tenant: Seeded, operation_type: str) -> None:
    assert await operation(session, tenant, operation_type=operation_type)

  async def test_running_a_recurring_schedule_now_is_not_one(self, session: AsyncSession, tenant: Seeded) -> None:
    async with refused(session) as refusal:
      await operation(session, tenant, operation_type="run_recurring_schedule_now")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", TYPE_CHECK)
