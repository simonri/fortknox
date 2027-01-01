"""The rules behind the approval doors (ported early by agent.api.01): ports of src/lib/pending-operations/__tests__/
{period-lock,resolve-handled,reject,record-app-approval,approval-refusal,refusal-answer,commit-order,shared-acknowledgment,
bulk-commit-budget}.test.ts. What a route shows of them is in test_pending_operations_routes.py and
test_pending_commit_routes.py."""

from typing import Any

import pytest
from api.agent.pending import record_app_approval as approval
from api.agent.pending import reject as rejection
from api.agent.pending import resolve_handled as handled
from api.agent.pending.approval_refusal import commit_refusal_answer, person_refusal_text, strip_agent_wording
from api.agent.pending.bulk_commit_budget import StartBudget
from api.agent.pending.commit_order import oldest_staged_first
from api.agent.pending.handled_elsewhere import is_handled_elsewhere
from api.agent.pending.period_lock import staged_period_lock, staged_period_lock_note, staged_posting_date, with_period_locks
from api.agent.pending.reject import reject_pending_operations
from api.agent.pending.resolve_handled import resolve_handled_proposals
from api.agent.pending.shared_acknowledgment import shared_acknowledgment_group
from api.bookkeeping.period_status import PeriodLockForDate, PeriodStatusForDate
from api.tests.agent.conftest import Calls, pending_operation
from api.tests.agent.test_pending_operations_routes import MISSING, booked_row, rejections, stored
from api.tests.fixtures.pg import Seeded, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BEHIND_LOCK_DATE = PeriodLockForDate(PeriodStatusForDate("fp-2026", "locked", "2026-10-31", False), "company_lock_date")
YEAR_LOCKED = PeriodLockForDate(PeriodStatusForDate("fp-2026", "locked", "2026-11-10", False), "fiscal_period")
YEAR_CLOSED = PeriodLockForDate(PeriodStatusForDate("fp-2025", "closed", None, False), "fiscal_period")
OPEN = PeriodLockForDate(PeriodStatusForDate("fp-2026", "open", None, False), None)
UNREAD = PeriodLockForDate(PeriodStatusForDate(None, "locked", None, True), None)


def voucher(entry_date: str | None) -> dict[str, Any]:
  return {"operation_type": "create_voucher", "params": {"entry_date": entry_date}, "preview_data": {}}


class TestPeriodLock:
  def test_reads_the_posting_date_of_the_judged_types_only(self) -> None:
    assert staged_posting_date(voucher("2026-10-05")) == "2026-10-05"
    assert staged_posting_date({"operation_type": "categorize_transaction", "params": {}, "preview_data": {"date": "2026-10-07"}}) == "2026-10-07"
    dated = {"params": {"entry_date": "2026-10-05", "period_end": "2026-10-31"}, "preview_data": {"date": "2026-10-05"}}
    for operation_type in ("create_invoice", "submit_vat_declaration", "ignore_transaction", "unlock_period", "toString"):
      assert staged_posting_date({"operation_type": operation_type, **dated}) is None

  @pytest.mark.parametrize("date", [None, "5 oktober", "2026-02-31"])
  def test_a_row_without_a_readable_date_has_none(self, date: str | None) -> None:
    assert staged_posting_date(voucher(date)) is None
    assert staged_posting_date({"operation_type": "categorize_transaction", "params": None, "preview_data": None}) is None

  def test_states_the_lock_as_a_stop(self) -> None:
    stop = {"period_id": "fp-2026", "status": "locked"}
    assert staged_period_lock("2026-10-05", BEHIND_LOCK_DATE) == {**stop, "lock_date": "2026-10-31", "date": "2026-10-05"}
    # A year's own lock date is when it was locked, never a through-date.
    assert staged_period_lock("2026-06-01", YEAR_LOCKED) == {**stop, "lock_date": None, "date": "2026-06-01"}
    assert staged_period_lock("2025-06-01", YEAR_CLOSED) == {"period_id": "fp-2025", "status": "closed", "lock_date": None, "date": "2025-06-01"}
    assert [staged_period_lock("2026-11-03", lock) for lock in (OPEN, UNREAD, None)] == [None, None, None]

  def test_tells_the_stager_why_and_both_ways_on(self) -> None:
    behind = staged_period_lock_note(voucher("2026-10-05"), "2026-10-05", BEHIND_LOCK_DATE) or ""
    assert behind.startswith("PERIOD LOCKED: 2026-10-05 is on or before the company lock date (bookkeeping is locked through 2026-10-31)")
    assert all(
      part in behind
      for part in (
        "cannot be approved as it stands",
        "refused with PERIOD_LOCKED and nothing is booked",
        "a date in an open period",
        "gnubok_update_bookkeeping_lock",
      )
    )
    year = staged_period_lock_note(voucher("2026-06-01"), "2026-06-01", YEAR_LOCKED) or ""
    assert "2026-06-01 is in a locked fiscal year" in year
    assert "gnubok_unlock_period" in year
    assert "2026-11-10" not in year
    closed = staged_period_lock_note(voucher("2025-06-01"), "2025-06-01", YEAR_CLOSED) or ""
    assert closed.startswith("PERIOD CLOSED: 2025-06-01")
    assert "A closed year is not unlocked" in closed
    assert "unlock_period" not in closed

  def test_tells_the_stager_nothing_otherwise(self) -> None:
    assert staged_period_lock_note(voucher("2026-11-03"), "2026-11-03", OPEN) is None
    assert staged_period_lock_note(voucher("2026-10-05"), "2026-10-05", UNREAD) is None
    assert staged_period_lock_note(voucher("2026-10-05"), "2026-10-05", None) is None
    assert staged_period_lock_note(voucher("2026-10-05"), "2026-10-31", BEHIND_LOCK_DATE) is None
    vat = {"operation_type": "submit_vat_declaration", "params": {"period_end": "2026-10-31"}, "preview_data": {}}
    assert staged_period_lock_note(vat, "2026-10-31", BEHIND_LOCK_DATE) is None

  @pytest.mark.asyncio
  async def test_lists_the_rows_as_stored_when_no_lock_was_read(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    read = Calls(RuntimeError("no answer"))
    monkeypatch.setattr("api.agent.pending.period_lock.resolve_period_locks_for_dates", read)
    unjudged = [{"operation_type": "create_invoice", "params": {"invoice_date": "2026-10-05"}, "preview_data": {}}]
    assert await with_period_locks(session, tenant.company_id, unjudged) == unjudged
    assert read.seen == []
    assert await with_period_locks(session, tenant.company_id, [voucher("2026-10-05")]) == [voucher("2026-10-05")]
    assert len(read.seen) == 1


@pytest.mark.asyncio
class TestResolveHandled:
  async def staged(self, session: AsyncSession, tenant: Seeded, operation_type: str, params: dict[str, Any], **values: Any) -> dict[str, Any]:
    return await stored(session, await pending_operation(session, tenant, None, operation_type=operation_type, params=params, **values))

  async def test_closes_what_a_booked_row_makes_impossible_and_nothing_else(self, session: AsyncSession, tenant: Seeded) -> None:
    booked = str(await booked_row(session, tenant))
    unbooked = str(await insert_transaction(session, tenant.company_id, tenant.user_id))
    ignored = str(await insert_transaction(session, tenant.company_id, tenant.user_id))
    await session.execute(text("UPDATE transactions SET is_ignored = true WHERE id = CAST(:id AS uuid)"), {"id": ignored})
    dead = [
      await self.staged(session, tenant, "categorize_transaction", {"transaction_id": booked}, risk_level="medium"),
      await self.staged(session, tenant, "bulk_book_transactions", {"tx_ids": [unbooked, booked]}),
      await self.staged(session, tenant, "ignore_transaction", {"transaction_id": booked}),
    ]
    alive = [
      await self.staged(session, tenant, "categorize_transaction", {"transaction_id": unbooked}),
      await self.staged(session, tenant, "categorize_transaction", {"transaction_id": MISSING}),
      await self.staged(session, tenant, "categorize_transaction", {"transaction_id": ignored}),
      await self.staged(session, tenant, "attach_document_to_transaction", {"transaction_id": booked}),
      await self.staged(session, tenant, "categorize_transaction", {"transaction_id": booked}, status="committing"),
    ]

    closed = await resolve_handled_proposals(session, tenant.company_id, [*dead, *alive])

    assert sorted(closed) == sorted(op["id"] for op in dead)
    assert [(await stored(session, op["id"]))["status"] for op in alive] == [op["status"] for op in alive]
    row = await stored(session, dead[0]["id"])
    assert (row["status"], row["rejection_category"]) == ("rejected", "superseded")
    assert is_handled_elsewhere(row)
    (event,) = await rejections(session, dead[0]["id"])
    assert event == {
      "payload": {
        "operation_id": dead[0]["id"],
        "operation_type": "categorize_transaction",
        "risk_level": "medium",
        "channel": "system",
        "has_reason": False,
        "reason": "already_booked",
      },
      "actor": {"type": "system", "id": "pending-operations/resolve-handled"},
    }

  async def test_reports_only_what_it_closed(self, session: AsyncSession, tenant: Seeded) -> None:
    params = {"transaction_id": str(await booked_row(session, tenant))}
    listed = await self.staged(session, tenant, "categorize_transaction", params, status="committing")
    # Listed as pending, approved meanwhile.
    assert await resolve_handled_proposals(session, tenant.company_id, [{**listed, "status": "pending"}]) == []

  async def test_a_failed_read_closes_nothing(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handled, "_close_handled", Calls(RuntimeError("no answer")))
    assert await resolve_handled_proposals(session, tenant.company_id, []) == []

  async def test_only_this_sweeps_rejection_is_handled_elsewhere(self) -> None:
    mark = {"auto_rejected": True, "reason": "already_booked"}
    assert is_handled_elsewhere({"status": "rejected", "result_data": mark})
    for other in (
      {"status": "committed", "result_data": mark},
      {"status": "rejected", "result_data": None},
      {"status": "rejected", "result_data": {**mark, "reason": "expired"}},
      {"status": "rejected", "result_data": {"reason": "already_booked"}},
    ):
      assert not is_handled_elsewhere(other)


@pytest.mark.asyncio
class TestReject:
  async def reject(self, session: AsyncSession, tenant: Seeded, ids: list[str], actor: dict[str, Any], **over: Any) -> dict[str, Any]:
    request = {"companyId": tenant.company_id, "ids": ids, "actor": {"userId": tenant.user_id, **actor}, "channel": "mcp", **over}
    return await reject_pending_operations(session, request)

  @pytest.mark.parametrize(("kind", "recorded"), [("api_key", "api_key"), ("mcp_oauth", "api_key"), ("service_account", "service_account"), ("user", "user")])
  async def test_records_which_credential_rejected(self, session: AsyncSession, tenant: Seeded, kind: str, recorded: str) -> None:
    operation_id = await pending_operation(session, tenant, None)
    answer = await self.reject(session, tenant, [operation_id], {"type": kind, "id": "key-1", "label": "Byråns agent"}, withdrawn=True)
    assert answer == {"ok": True, "outcomes": [{"id": operation_id, "outcome": "rejected"}]}
    row = await stored(session, operation_id)
    # A bare no: no category and no reason.
    assert (row["status"], row["rejection_category"], row["rejection_reason"]) == ("rejected", None, None)
    assert row["result_data"] == {"rejected_by": str(tenant.user_id), "rejected_via": kind, "actor_id": "key-1", "withdrawn": True}
    (event,) = await rejections(session, operation_id)
    assert event["actor"] == {"type": recorded, "id": "key-1", "label": "Byråns agent"}
    assert (event["payload"]["channel"], event["payload"]["has_reason"], event["payload"]["withdrawn"]) == ("mcp", False, True)

  async def test_keeps_the_rejection_when_the_audit_append_fails(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rejection, "append_processing_history_with_session", Calls(RuntimeError("no")))
    operation_id = await pending_operation(session, tenant, None)
    assert (await self.reject(session, tenant, [operation_id], {"type": "user"}))["outcomes"][0]["outcome"] == "rejected"
    assert (await stored(session, operation_id))["status"] == "rejected"

  async def test_a_malformed_id_fails_the_fetch(self, session: AsyncSession, tenant: Seeded) -> None:
    answer = await self.reject(session, tenant, ["op-1"], {"type": "user"})
    assert (answer["ok"], answer["stage"], answer["error"]["code"]) == (False, "fetch", "22P02")


@pytest.mark.asyncio
async def test_an_approval_that_cannot_be_recorded_stands(session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
  append = Calls(RuntimeError("no"))
  monkeypatch.setattr(approval, "append_processing_history_with_session", append)
  operation = {"id": MISSING, "operation_type": "create_customer", "risk_level": "low"}
  await approval.record_app_approval(
    session, company_id=tenant.company_id, user_id=tenant.user_id, operation=operation, commit_method="user_accept", outcome="failed"
  )
  assert len(append.seen) == 1


class TestRefusalWording:
  def test_strips_what_was_written_for_an_agent(self) -> None:
    assert strip_agent_wording("Matcha raden (gnubok_match_transaction) i stället.") == "Matcha raden i stället."
    assert strip_agent_wording("Redan betald. Kör om med allow_duplicate=true. Kontrollera först.") == "Redan betald. Kontrollera först."
    assert strip_agent_wording("ENTRY_NOT_OPEN") == ""
    sentence = "Beloppet 1 250,50 kr den 2026-10-05 stämmer inte. Kontrollera raden."
    assert strip_agent_wording(sentence) == sentence
    assert strip_agent_wording(None) == strip_agent_wording("") == ""

  def test_gives_a_person_swedish_or_nothing(self) -> None:
    assert person_refusal_text("Underlaget är redan bokfört.") == "Underlaget är redan bokfört."
    assert person_refusal_text("Resource already deleted") is None
    assert person_refusal_text("Kör om med allow_duplicate=true.") is None

  def test_the_refusals_own_answer(self) -> None:
    remediation = {"description": "Unlock the year"}
    brought = {"error": "Året är låst.", "data": {"message_en": "The year is locked.", "remediation": remediation}}
    assert commit_refusal_answer(brought) == {"message_sv": "Året är låst.", "message_en": "The year is locked.", "remediation": remediation}
    assert commit_refusal_answer({"error": "Året är låst."}) == {}
    assert commit_refusal_answer({"data": {"message_en": "The year is locked."}}) == {}
    assert commit_refusal_answer({"error": "Året är låst.", "data": {"remediation": remediation}}) == {"remediation": remediation}
    assert commit_refusal_answer({"data": {"remediation": {"description": " "}}}) == {}


class TestCommitOrder:
  def test_oldest_first_by_the_stored_text(self) -> None:
    def at(**times: str) -> dict[str, dict[str, Any]]:
      return {id_: {"created_at": f"2026-03-02T10:00:{time}+00:00"} for id_, time in times.items()}

    assert oldest_staged_first(["pay", "book", "register"], at(pay="03", register="01", book="02")) == ["register", "book", "pay"]
    assert oldest_staged_first(["later", "earlier"], at(later="01.000450", earlier="01.000120")) == ["earlier", "later"]
    assert oldest_staged_first(["fraction", "whole"], at(fraction="01.5", whole="01")) == ["whole", "fraction"]

  def test_keeps_the_given_order_for_a_tie_and_an_id_without_a_row_last(self) -> None:
    rows = {"a": {"created_at": "2"}, "b": {"created_at": "2"}, "old": {"created_at": "1"}, "undated": {"created_at": None}}
    ids = ["missing", "b", "undated", "a", "old"]
    assert oldest_staged_first(ids, rows) == ["old", "b", "a", "missing", "undated"]
    assert ids == ["missing", "b", "undated", "a", "old"]


class TestSharedAcknowledgment:
  def group(self, operation_type: str, params: Any = None, preview: Any = None, risk_level: str = "high") -> str | None:
    return shared_acknowledgment_group({"operation_type": operation_type, "risk_level": risk_level, "params": params, "preview_data": preview})

  def test_groups_a_new_samlingsverifikat_without_individual_risk(self) -> None:
    assert self.group("bulk_book_transactions") == "bulk_book_create_new"
    for params in ({"existing_journal_entry_id": "je-1"}, {"force": True}, {"allow_duplicate": True}):
      assert self.group("bulk_book_transactions", params) is None
    for preview in ({"compliance_warning": "Underlag saknas"}, {"vat_warnings": ["x"]}):
      assert self.group("bulk_book_transactions", {}, preview) is None
    assert self.group("bulk_book_transactions", {"existing_journal_entry_id": " "}, {"vat_warnings": []}) == "bulk_book_create_new"
    assert self.group("bulk_book_transactions", risk_level="medium") is None
    assert self.group("create_voucher") is None

  def test_groups_a_webshop_order_that_shows_what_it_posts_and_warns_of_nothing(self) -> None:
    preview = {"warnings": [], "journal_entry": {"lines": [{"account_number": "1686"}]}}
    assert self.group("book_webshop_order", {}, preview) == "webshop_order_book"
    for other in (
      {**preview, "warnings": ["foreign_vat"]},
      {"journal_entry": preview["journal_entry"]},
      {**preview, "compliance_warning": "x"},
      {**preview, "journal_entry": {"lines": []}},
      {**preview, "journal_entry": None},
      None,
    ):
      assert self.group("book_webshop_order", {}, other) is None
    assert self.group("book_webshop_day", {}, preview) is None
    assert self.group("book_webshop_order", {}, preview, risk_level="medium") is None


def test_the_start_budget_always_starts_the_first_then_only_until_it_is_spent() -> None:
  clock = [0.0]
  budget = StartBudget(1000, lambda: clock[0])
  clock[0] = 5000
  assert [budget.try_start(), budget.try_start()] == [True, False]
  clock[0] = 0
  budget = StartBudget(1000, lambda: clock[0])
  starts = []
  for now in (0, 999, 1000, 1500):
    clock[0] = now
    starts.append(budget.try_start())
  assert starts == [True, True, False, False]
