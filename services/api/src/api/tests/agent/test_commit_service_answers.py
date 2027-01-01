"""What an approval answers for services whose own behaviour is tested elsewhere (year-end, arkiv facts, the matched-inbox batch, AGI, the
schedule update), from the parts of src/lib/pending-operations/commit.ts that Accounted's executor suites leave to them."""

from dataclasses import replace
from typing import Any

import pytest
from api.agent.pending.commit import dispatch, invoices, registers, salary, transactions, vouchers
from api.invoices.apply_recurring_schedule_update import ApplyRecurringScheduleUpdateResult
from api.operations import imports
from api.operations.registry import operation_for_pending_type
from api.operations.types import OperationOutcome
from api.salary.agi.generate_declaration import AgiDeclarationResult
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls, set_role
from api.tests.agent.rows import insert_row

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"


class TestYearEnd:
  async def sale(self, world: CommitWorld) -> str:
    await world.settings(entity_type="aktiebolag")
    await world.chart("1930", "2081", "2091", "2098", "2099", "3001", "8999")
    await world.voucher(("1930", 1000, 0), ("3001", 0, 1000))
    return str(world.tenant.fiscal_period_id)

  async def test_closes_the_year_and_opens_the_next(self, world: CommitWorld) -> None:
    period = await self.sale(world)
    data = await world.done("run_year_end", {"fiscal_period_id": period})
    assert await world.lines(data["closing_entry_id"]) == {"2099": -1000, "3001": 1000}
    assert (await world.row("fiscal_periods", period))["is_closed"] is True
    opening = await world.row("journal_entries", data["opening_balance_entry_id"])
    assert str(opening["fiscal_period_id"]) == str(data["next_period_id"])

  async def test_opening_balances_only_once(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    period = await self.sale(world)
    closed = await world.done("run_year_end", {"fiscal_period_id": period})
    params = {"closed_period_id": period, "next_period_id": str(closed["next_period_id"])}
    assert (await world.approve("set_opening_balances", params)).refusal == (409, vouchers.OPENING_BALANCE_EXISTS_CODE, "rejected")
    generate = Calls({"id": "ib-1"})
    monkeypatch.setattr(vouchers, "generate_opening_balances", generate)
    assert await world.done("set_opening_balances", params) == {"opening_balance_entry_id": "ib-1"}
    assert generate.seen[0][0][3:5] == (params["closed_period_id"], params["next_period_id"])

  async def test_nothing_to_revalue_is_a_success(self, world: CommitWorld) -> None:
    data = await world.done("run_currency_revaluation", {"fiscal_period_id": await self.sale(world), "closing_date": "2026-12-31"})
    assert (data["entry_id"], data["items_revalued"]) == (None, 0)


class TestRegisters:
  async def test_an_arkiv_fact_and_its_refusal(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    propose = Calls({"fact_id": "f1"})
    monkeypatch.setattr(registers, "commit_arkiv_propose_fact", propose)
    assert await world.done("arkiv_propose_fact", {"predicate": "hyr"}) == {"fact_id": "f1"}
    assert propose.seen[0][0][1:] == (world.tenant.user_id, world.company, {"predicate": "hyr"})
    monkeypatch.setattr(registers, "commit_arkiv_propose_fact", Calls(registers.ProposeFactRefusal("Dokumentet finns inte", 404)))
    approved = await world.approve("arkiv_propose_fact", {})
    assert (approved.refusal, approved.result["error"]) == ((404, None, "rejected"), "Dokumentet finns inte")

  async def test_a_schedule_left_half_updated_says_so(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    line = {"description": "Hosting", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 25}
    staged = {"customer_id": await world.customer(), "name": "Hosting", "day_of_month": 1, "items": [line]}
    schedule = str((await world.done("create_recurring_schedule", staged))["recurring_schedule_id"])
    params = {"schedule_id": schedule, "changes": {"name": "Drift"}}
    for restored, code in ((False, "INVOICE_RECURRING_UPDATE_PARTIAL"), (True, None)):
      result = ApplyRecurringScheduleUpdateResult(ok=False, stage="items", error={"message": "deadlock"}, items_restored=restored, header_restored=restored)
      monkeypatch.setattr(registers, "apply_recurring_schedule_update", Calls(result))
      approved = await world.approve("update_recurring_schedule", params)
      assert (approved.refusal, "deadlock" in approved.result["error"]) == ((500, code, "rejected"), True)


class TestTransactions:
  async def test_the_matched_inbox_batch_counts_what_it_booked(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    book = Calls({"booked": [{"item_id": "a"}], "skipped": [{"item_id": "b"}, {"item_id": "c"}]})
    monkeypatch.setattr(transactions, "bulk_book_matched_inbox_items", book)
    ids = [MISSING]
    data = await world.done("bulk_book_inbox_items", {"item_ids": ids, "category": "expense_software"})
    assert (data["booked_count"], data["skipped_count"], data["booked"]) == (1, 2, [{"item_id": "a"}])
    assert book.seen[0][0][3]["item_ids"] == ids
    assert (await world.approve("bulk_book_inbox_items", {"item_ids": []})).refusal == (400, None, "rejected")


class TestAgi:
  async def test_answers_the_declaration_and_where_to_read_it(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    made = AgiDeclarationResult(ok=True, agi_declaration_id="agi-1", period_year=2026, period_month=6, employee_count=2, is_correction=False)
    monkeypatch.setattr(salary, "generate_agi_declaration", Calls(made))
    data = await world.done("generate_agi", {"salary_run_id": "run-1"})
    assert data == {
      "agi_declaration_id": "agi-1",
      "period": "2026-06",
      "employee_count": 2,
      "is_correction": False,
      "download_url": "/api/salary/runs/run-1/agi/xml",
    }


class TestDailyBatches:
  async def test_the_batchs_refusal_keeps_its_code(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal: dict[str, Any] = {"ok": False, "message": "Inget att skicka", "code": "REMINDER_BATCH_EMPTY", "status": 409}
    monkeypatch.setattr(dispatch, "reminder_batch_approval_refusal", Calls(None))
    monkeypatch.setattr(invoices, "commit_reminder_daily_batch", Calls(refusal))
    approved = await world.approve("reminder_daily_batch", {})
    assert approved.refusal[1:] == ("REMINDER_BATCH_EMPTY", "rejected")


class TestUndoSieImport:
  """undo_sie_import has no executor of its own: the operation imports.sie.undo queues the storno after the owner/admin gate."""

  async def approve(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> tuple[str, Any, Calls]:
    started = Calls(None)
    monkeypatch.setattr(imports.sie, "run_sie_worker_after_commit", lambda import_id: started.seen.append(((import_id,), {})))
    job = {
      "filename": "bokforing.se",
      "sie_type": 4,
      "file_hash": "h",
      "status": "completed",
      "job_state": "completed",
      "job_kind": "import",
      "job_phase": "finalize",
    }
    row = {"company_id": world.company, "user_id": world.tenant.user_id, "fiscal_period_id": world.tenant.fiscal_period_id}
    import_id = str(await insert_row(world.session, "sie_imports", **row, **job))
    return import_id, await world.approve("undo_sie_import", {"import_id": import_id}), started

  async def test_queues_the_undo(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    import_id, approved, started = await self.approve(world, monkeypatch)
    data = approved.result["data"]
    assert (str(data["import_id"]), data["action"], data["state"], data["accepted"]) == (import_id, "undo", "undoing", True)
    assert (approved.row["status"], (await world.row("sie_imports", import_id))["job_state"], len(started.seen)) == ("committed", "undoing", 1)

  async def test_refuses_an_approver_who_is_not_owner_or_admin(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await set_role(world.session, world.tenant, "member")
    import_id, approved, started = await self.approve(world, monkeypatch)
    assert (approved.result["code"], approved.result["status"]) == ("FORBIDDEN", "failed")
    assert ((await world.row("sie_imports", import_id))["job_state"], started.seen) == ("completed", [])


class TestRegisteredOperation:
  @pytest.mark.parametrize(
    ("data", "answered"),
    [
      ({}, {"warnings": ["nytt"]}),
      ({"id": "a"}, {"id": "a", "warnings": ["nytt"]}),
      ({"warnings": ["eget"]}, {"warnings": ["eget"]}),
      ([], []),
      (None, None),
    ],
  )
  async def test_keeps_the_writes_warnings_beside_its_data(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, data: Any, answered: Any) -> None:
    operation = operation_for_pending_type("unlock_period")
    assert operation is not None
    run = Calls(OperationOutcome(ok=True, data=data, warnings=["nytt"]))
    monkeypatch.setattr(dispatch, "operation_for_pending_type", lambda _type: replace(operation, run=run))
    assert await world.done("unlock_period", {"fiscal_period_id": MISSING}) == answered

  async def test_what_no_path_names_is_said_as_accounted_says_it(self, world: CommitWorld) -> None:
    """`join('.') ?? 'params'` leaves an empty path empty; `join('.') || 'params'` does not."""
    staged = {
      "revoke_grant": {"grant_id": MISSING, "unknown": 1},
      "update_customer": {"customer_id": MISSING, "changes": {"name": "x", "unknown": 1}},
    }
    errors = {kind: (await world.approve(kind, params)).result["error"] for kind, params in staged.items()}
    assert errors == {"revoke_grant": 'Invalid : Unrecognized key: "unknown"', "update_customer": 'Invalid params: Unrecognized key: "unknown"'}
