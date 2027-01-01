"""The sweep of operations stuck in 'committing'. Port of src/lib/pending-operations/__tests__/recover-stuck-committing.test.ts (15), on real
rows: a failed probe is an id Postgres cannot read, a failed write a status the table refuses."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from api.agent import service
from api.agent.pending import recover_stuck_committing as sweep_module
from api.agent.pending.recover_stuck_committing import STUCK_COMMITTING_THRESHOLD_MINUTES, build_recovery_update, find_posted_evidence
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import insert_row
from api.tests.fixtures.pg import insert_cash_account

pytestmark = pytest.mark.asyncio

AT = datetime(2026, 7, 22, tzinfo=UTC)
SWEPT = datetime(2026, 7, 22, 2, 30, tzinfo=UTC)
MISSING = "00000000-0000-4000-8000-000000000000"


class LogSpy:
  def __init__(self) -> None:
    self.lines: list[tuple[str, dict[str, Any]]] = []

  def warning(self, event: str, **fields: Any) -> None:
    assert event == "pending_op_recovery"
    self.lines.append(("warn", fields))

  def error(self, event: str, **fields: Any) -> None:
    assert event == "pending_op_recovery"
    self.lines.append(("error", fields))


class TestBuildRecoveryUpdate:
  async def test_evidence_finalizes_it_as_recovered(self) -> None:
    update = build_recovery_update({"updated_at": AT}, "transaction_booked", SWEPT)
    assert (update["status"], update["resolved_at"], update["result_data"]["recovered"]) == ("committed", SWEPT, True)
    assert update["result_data"]["recovery"] == {
      "reason": "stuck_committing",
      "evidence": "transaction_booked",
      "stuck_since": "2026-07-22T00:00:00+00:00",
      "swept_at": "2026-07-22T02:30:00.000Z",
    }

  async def test_without_evidence_the_outcome_is_unknown(self) -> None:
    update = build_recovery_update({"updated_at": AT}, None, SWEPT)
    result = update["result_data"]
    assert (update["status"], result["outcome_unknown"], result["reason"], "auto_rejected" in result) == ("unknown", True, "stuck_committing", False)
    assert (result["recovery"]["evidence"], result["recovery"]["stuck_since"]) == (None, "2026-07-22T00:00:00+00:00")
    assert "re-staging" in result["recovery"]["note"]


class TestFindPostedEvidence:
  async def find(self, world: CommitWorld, operation_type: str, **params: Any) -> str | None:
    return await find_posted_evidence(world.session, {"company_id": world.company, "operation_type": operation_type, "params": params})

  async def test_a_booked_row_shows_its_categorization(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    booked, open_ = await world.transaction(journal_entry_id=entry), await world.transaction()
    assert await self.find(world, "categorize_transaction", transaction_id=booked) == "transaction_booked"
    assert await self.find(world, "categorize_transaction", transaction_id=open_) is None
    assert await self.find(world, "categorize_transaction") is None
    # Staged to post a second verifikat: the row was booked before the executor ran.
    assert await self.find(world, "categorize_transaction", transaction_id=booked, allow_duplicate=True) is None

  async def test_the_exact_pair_of_row_and_verifikat_is_linked(self, world: CommitWorld) -> None:
    account = await insert_cash_account(world.session, world.company, "1930", is_primary=True)
    entry = await world.voucher(("5410", 30, 0), ("1930", 0, 30))
    anchored, joined = await world.transaction(-30, journal_entry_id=entry), await world.transaction(-100, cash_account_id=account)
    # One bank row settled by two verifikat is held by links, not by journal_entry_id.
    parts = [await world.voucher(("5410", amount, 0), ("1930", 0, amount)) for amount in (60, 40)]
    await world.done("reconciliation_match", {"account_key": f"bank:{account}", "pairs": [{"external_ids": [joined], "journal_entry_ids": parts}]})
    assert (await world.row("transactions", joined))["journal_entry_id"] is None
    for row, own, other in ((anchored, entry, parts[0]), (joined, parts[1], entry)):
      linked = await self.find(world, "link_transaction_journal_entry", transaction_id=row, journal_entry_id=own)
      assert linked == "transaction_linked_to_target_entry"
      assert await self.find(world, "link_transaction_journal_entry", transaction_id=row, journal_entry_id=other) is None

  async def test_a_payment_row_of_the_exact_pair(self, world: CommitWorld) -> None:
    row, paid, other = await world.transaction(1250), await world.invoice(), await world.invoice(invoice_number="F-2")
    await insert_row(
      world.session,
      "invoice_payments",
      company_id=world.company,
      user_id=world.tenant.user_id,
      invoice_id=paid,
      transaction_id=row,
      amount=1250,
      payment_date=date(2026, 6, 1),
    )
    assert await self.find(world, "match_transaction_invoice", transaction_id=row, invoice_id=paid) == "invoice_payment_recorded"
    assert await self.find(world, "match_transaction_invoice", transaction_id=row, invoice_id=other) is None

  async def test_other_types_have_no_probe(self) -> None:
    for operation_type in ("create_customer", "send_invoice", "lock_period", "create_voucher"):
      row = {"company_id": MISSING, "operation_type": operation_type, "params": {"transaction_id": "tx-1"}}
      assert await find_posted_evidence(None, row) is None  # type: ignore[arg-type]


class TestSweep:
  async def stuck(self, world: CommitWorld, operation_type: str = "create_customer", *, minutes: int = 20, **params: Any) -> str:
    return await world.stage(operation_type, params, status="committing", updated_at=datetime.now(UTC) - timedelta(minutes=minutes))

  async def sweep(self, world: CommitWorld, log: LogSpy | None = None, **options: Any) -> tuple[int, int, int, int]:
    summary = await service.recover_stuck_committing_operations(world.session, log=log or LogSpy(), **options)
    return summary["scanned"], summary["committed"], summary["unknown"], summary["skipped"]

  async def test_drives_what_is_past_the_threshold_to_a_terminal_status(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    booked = await self.stuck(world, "categorize_transaction", transaction_id=await world.transaction(journal_entry_id=entry))
    unknown = await self.stuck(world)
    in_flight = await self.stuck(world, minutes=STUCK_COMMITTING_THRESHOLD_MINUTES - 1)
    waiting = await world.stage("create_customer", updated_at=datetime.now(UTC) - timedelta(minutes=20))
    log = LogSpy()

    assert await self.sweep(world, log) == (2, 1, 1, 0)

    row = await world.read(booked)
    assert (row["status"], row["result_data"]["recovered"], row["resolved_at"] is not None) == ("committed", True, True)
    row = await world.read(unknown)
    assert (row["status"], row["result_data"]["outcome_unknown"], row["resolved_at"] is not None) == ("unknown", True, True)
    assert [(await world.read(id_))["status"] for id_ in (in_flight, waiting)] == ["committing", "pending"]
    # Verified present needs nobody; an unknown outcome needs a person.
    lines = {fields["pendingOperationId"]: (level, fields) for level, fields in log.lines}
    assert {id_: (level, fields["outcome"]) for id_, (level, fields) in lines.items()} == {booked: ("warn", "committed"), unknown: ("error", "unknown")}
    fields = lines[booked][1]
    assert (fields["companyId"], fields["operationType"]) == (str(world.company), "categorize_transaction")
    assert (fields["evidence"], fields["ageMinutes"]) == ("transaction_booked", 20)
    # Terminal: the next run finds nothing.
    assert await self.sweep(world) == (0, 0, 0, 0)

  @pytest.mark.parametrize(("options", "level"), [({}, "error"), ({"failure_level": "warn"}, "warn")])
  async def test_a_failed_probe_leaves_the_row_for_the_next_run(self, world: CommitWorld, options: dict[str, Any], level: str) -> None:
    failing = await self.stuck(world, "categorize_transaction", transaction_id="no-uuid")
    other = await self.stuck(world)
    log = LogSpy()
    assert await self.sweep(world, log, **options) == (2, 0, 1, 1)
    assert [(await world.read(id_))["status"] for id_ in (failing, other)] == ["committing", "unknown"]
    (line,) = [(seen, fields) for seen, fields in log.lines if fields["pendingOperationId"] == failing]
    assert (line[0], line[1]["outcome"], "no-uuid" in line[1]["error"]) == (level, "skipped_probe_error", True)

  async def test_a_failed_write_is_logged_at_the_callers_level_too(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    operation = await self.stuck(world)
    monkeypatch.setattr(sweep_module, "build_recovery_update", lambda *_: {"status": "nonsense", "resolved_at": SWEPT, "result_data": {}})
    log = LogSpy()
    assert await self.sweep(world, log, failure_level="warn") == (1, 0, 0, 1)
    assert [(level, fields["outcome"]) for level, fields in log.lines] == [("warn", "skipped_write_error")]
    assert (await world.read(operation))["status"] == "committing"

  async def test_a_row_resolved_meanwhile_is_left_as_it_is(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    operation = await self.stuck(world)

    async def finalized_meanwhile(*_: Any) -> None:
      await world.execute("UPDATE pending_operations SET status = 'committed', resolved_at = now() WHERE id = :id", id=operation)

    monkeypatch.setattr(sweep_module, "find_posted_evidence", finalized_meanwhile)
    log = LogSpy()
    assert await self.sweep(world, log) == (1, 0, 0, 1)
    assert [fields["outcome"] for _, fields in log.lines] == ["lost_cas"]
    row = await world.read(operation)
    assert (row["status"], row["result_data"]) == ("committed", None)

  async def test_nothing_stuck_answers_zeros(self, world: CommitWorld) -> None:
    assert await self.sweep(world) == (0, 0, 0, 0)
