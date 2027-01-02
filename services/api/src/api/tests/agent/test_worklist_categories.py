"""The worklist's counts over real rows. Ports of src/lib/worklist/__tests__/{categories (the counts), count-failure-log}.test.ts; the lists
are in test_worklist_due.py and test_worklist_suggested_matches.py."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from api.agent.worklist import categories
from api.agent.worklist.categories import CollectionWork
from api.agent.worklist.failed_reads import log_and_zero, read_or, watch_count_failures
from api.bookkeeping.service import verifikat_without_documents
from api.supplier_invoices.lifecycle import can_approve_supplier_invoice
from api.tests.agent.worklist_world import OTHER, LogLines, Work
from api.tests.fixtures.pg import as_user, insert_user
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 8, 23, 10, tzinfo=UTC)
LATER = "2026-08-02T08:00:00+00:00"


async def count(work: Work, name: str, *args: Any, **options: Any) -> Any:
  return await getattr(categories, name)(work.session, work.company_id, *args, **options)


def ago(days: float) -> str:
  return (datetime.now(UTC) - timedelta(days=days)).isoformat()


# A count that answers 0 when the table its name stands beside cannot be read.
SOFT_FAILS = {
  "count_unbooked_transactions": ("FROM transactions", "book_transaction"),
  "count_open_bank_rows": ("FROM open_bank_rows", "book_transaction"),
  "count_found_pairs": ("FROM open_bank_rows", "inbox_document"),
  "count_unbooked_skattekonto_rows": ("FROM skattekonto_transactions", "book_skattekonto"),
  "count_inbox_documents": ("FROM invoice_inbox_items", "inbox_document"),
  "count_held_documents": ("FROM document_attachments", "document_relevance"),
  "count_unclassified_documents": ("FROM document_classifications", "document_unclassified"),
  "count_document_field_reviews": ("FROM document_extractions", "document_field_review"),
  "count_arkiv_findings": ("FROM arkiv_findings", "arkiv_finding"),
  "count_missed_agreement_payments": ("FROM agreement_obligations", "agreement_payment_missed"),
  "count_failed_peppol_deliveries": ("peppol_deliveries", "peppol_delivery_failed"),
  "count_collection_attention": ("FROM company JOIN collection_cases", "collection_attention"),
  "count_collection_settlements_to_book": ("FROM collection_settlements", "collection_settlements_to_book"),
  "count_collected_payments_to_book": ("FROM collection_collected_payments", "collected_payments_to_book"),
  "count_deadlines_needing_action": ("FROM deadlines", "deadline_action"),
  "count_pending_operations": ("FROM pending_operations", "pending_operations"),
  "count_reminder_batch_ready": ("FROM pending_operations", "reminder_batch_ready"),
  "count_reconciliation_due": ("FROM account_reconciliations", "reconciliation_due"),
  "count_verifikat_missing_document": ("journal_entry_no_doc_required", "verifikat_missing_document"),
}


@pytest.mark.parametrize("name", SOFT_FAILS)
async def test_a_count_that_cannot_be_read_is_zero_says_so_and_leaves_the_transaction_usable(work: Work, worklist_log: LogLines, name: str) -> None:
  needle, category = SOFT_FAILS[name]
  assert await count(work, name) == 0
  assert worklist_log.errors == []
  async with work.unreadable(needle):
    with watch_count_failures() as failed:
      assert await count(work, name) == 0
  assert failed == [category]
  assert [message for message, _ in worklist_log.errors] == [f"worklist count failed: {category}"]
  assert await count(work, "count_unbooked_transactions") == 0


class TestFailureLog:
  async def test_the_line_has_the_company_the_databases_message_and_its_code(self, work: Work, worklist_log: LogLines) -> None:
    async def denied() -> int:
      await work.session.execute(text("SELECT 1 / 0"))
      return 1

    assert await read_or(work.session, "document_relevance", work.company_id, 0, denied) == 0
    [(message, fields)] = worklist_log.errors
    assert message == "worklist count failed: document_relevance"
    assert fields == {"companyId": str(work.company_id), "reason": "division by zero", "code": "22012"}
    assert worklist_log.warnings == []

  @pytest.mark.parametrize(("sql", "code"), [("SELECT no_such_column FROM document_attachments", "42703"), ("SELECT 1 FROM no_such_table", "42P01")])
  async def test_a_column_or_table_not_migrated_yet_is_a_warning_and_no_failed_count(self, work: Work, worklist_log: LogLines, sql: str, code: str) -> None:
    async def read() -> int:
      await work.session.execute(text(sql))
      return 1

    with watch_count_failures() as failed:
      assert await read_or(work.session, "document_relevance", work.company_id, 0, read) == 0
    assert (failed, worklist_log.errors) == ([], [])
    [(message, fields)] = worklist_log.warnings
    assert message == "worklist count skipped, schema not migrated yet: document_relevance"
    assert fields["code"] == code
    assert "does not exist" in fields["reason"]

  async def test_a_watcher_hears_each_category_once_and_only_while_it_watches(self, work: Work, worklist_log: LogLines) -> None:
    def fail(category: str) -> None:
      log_and_zero(category, work.company_id, RuntimeError("boom"))

    async def elsewhere() -> None:
      with watch_count_failures() as others:
        fail("arkiv_finding")
      assert others == ["arkiv_finding"]

    with watch_count_failures() as failed:
      fail("book_transaction")
      fail("book_transaction")
      fail("deadline_action")
      # Another answer under way has a watcher of its own.
      await asyncio.create_task(elsewhere())
    fail("pending_operations")
    assert failed == ["book_transaction", "deadline_action"]
    assert len(worklist_log.errors) == 5


class TestBankRows:
  async def test_the_untriaged_rows_and_every_open_row(self, work: Work) -> None:
    await work.bank_row(-100)
    await work.bank_row(-100, is_business=True)
    await work.bank_row(-100, is_business=False)
    await work.bank_row(-100, is_ignored=True)
    await work.bank_row(-100, company_id=OTHER)
    assert await count(work, "count_unbooked_transactions") == 1
    # Triaged as business and never booked: still open work.
    assert await count(work, "count_open_bank_rows") == 2

  async def test_a_found_pair_is_an_open_row_without_underlag_that_an_open_item_looks_paid_by(self, work: Work) -> None:
    async def item(row: str, **columns: Any) -> None:
      await work.insert("invoice_inbox_items", **{"document_id": await work.document(), "bank_match_transaction_id": row, **columns})

    twice, has_underlag, booked, held, other = [await work.bank_row(-100 - n) for n in range(5)]
    await item(twice)
    await item(twice)
    await work.session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": await work.document(), "t": has_underlag})
    await item(has_underlag)
    await item(await work.bank_row(-1, is_ignored=True))
    await item(booked, created_journal_entry_id=str(uuid4()))
    await item(held, document_id=None)
    await item(other, company_id=OTHER)
    assert await count(work, "count_found_pairs") == 1


class TestSkattekontoRows:
  async def row(self, work: Work, day: str, **columns: Any) -> None:
    row = {"transaktionstext": "Moms", "belopp_skatteverket": -100, "status": "booked", "dedup_key": str(uuid4())}
    await work.insert("skattekonto_transactions", transaktionsdatum=day, **{**row, **columns})

  async def test_the_settled_rows_nobody_booked_or_ignored(self, work: Work, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unwanted(*_: Any) -> str:
      raise AssertionError("no row to date, so no ingående balans to read")

    with monkeypatch.context() as patch:
      patch.setattr(categories, "read_skattekonto_opening_date", unwanted)
      await self.row(work, "2026-09-02", status="upcoming")
      await self.row(work, "2026-09-02", is_ignored=True)
      await self.row(work, "2026-09-02", journal_entry_id=str(uuid4()))
      await self.row(work, "2026-09-02", company_id=OTHER)
      assert await count(work, "count_unbooked_skattekonto_rows") == 0
    await self.row(work, "2025-09-02")
    await self.row(work, "2026-09-02")
    # The account has no ingående balans.
    assert await count(work, "count_unbooked_skattekonto_rows") == 2

  async def test_the_rows_the_opening_balance_carries_are_left_out_unless_it_cannot_be_read(self, work: Work, monkeypatch: pytest.MonkeyPatch) -> None:
    for day in ("2025-12-31", "2026-01-01", "2026-09-02"):
      await self.row(work, day)
    await work.verifikat("2026-01-01", ("1630", 5000, 0), ("2099", 0, 5000), source_type="opening_balance")
    assert await count(work, "count_unbooked_skattekonto_rows") == 2

    async def broken(*_: Any) -> str:
      raise RuntimeError("boom")

    monkeypatch.setattr(categories, "read_skattekonto_opening_date", broken)
    assert await count(work, "count_unbooked_skattekonto_rows") == 3


class TestInboxDocuments:
  async def item(self, work: Work, document_id: str | None = None, **columns: Any) -> str:
    return await work.insert("invoice_inbox_items", **{"document_id": document_id or await work.document(), **columns})

  async def test_the_open_items_documents_each_once(self, work: Work) -> None:
    shared = await work.document()
    await self.item(work, shared)
    await self.item(work, shared)
    posted = await work.verifikat("2026-05-01", ("1930", 100, 0), ("3001", 0, 100))
    reversed_entry = await work.verifikat("2026-05-02", ("1930", 100, 0), ("3001", 0, 100), status="reversed")
    await self.item(work, await work.document(journal_entry_id=posted))
    # A reversed verifikat keeps its document and books nothing: the item is open again.
    await self.item(work, await work.document(journal_entry_id=reversed_entry))
    for link in ("created_supplier_invoice_id", "created_journal_entry_id", "matched_transaction_id"):
      await self.item(work, **{link: str(uuid4())})
    await self.item(work, routed_to_arkiv_at=LATER)
    await work.insert("invoice_inbox_items")
    await self.item(work, company_id=OTHER)
    assert await count(work, "count_inbox_documents") == 2

  async def test_the_items_that_ride_on_another_are_left_out_unless_the_pairing_cannot_be_read(self, work: Work) -> None:
    items = [await self.item(work) for _ in range(4)]
    asked: list[set[str]] = []

    async def companions(rows: Any) -> frozenset[str]:
      asked.append({row["id"] for row in rows})
      return frozenset(items[1:3])

    async def broken(_rows: Any) -> frozenset[str]:
      await work.session.execute(text("SELECT 1 / 0"))
      return frozenset()

    assert await count(work, "count_inbox_documents", companion_ids=companions) == 2
    assert asked == [set(items)]
    assert await count(work, "count_inbox_documents", companion_ids=broken) == 4


class TestDocuments:
  async def test_a_verifikat_without_underlag_counts_as_every_other_surface_counts_it(self, work: Work) -> None:
    for day in ("2026-05-01", "2026-05-02"):
      await work.verifikat(day, ("5410", 100, 0), ("1930", 0, 100))
    entry = await work.verifikat("2026-05-03", ("5410", 100, 0), ("1930", 0, 100))
    await work.document(journal_entry_id=entry)
    assert await count(work, "count_verifikat_missing_document") == 2
    page = await verifikat_without_documents(work.session, work.company_id)
    assert page["ok"]
    assert page["total_count"] == 2

  async def test_an_outsiders_refusal_counts_as_a_failed_read(self, work: Work, worklist_log: LogLines) -> None:
    await work.verifikat("2026-05-01", ("5410", 100, 0), ("1930", 0, 100))
    async with as_user(work.session, await insert_user(work.session)):
      assert await count(work, "count_verifikat_missing_document") == 0
    assert [fields["reason"] for _, fields in worklist_log.errors] == ["VERIFIKAT_WITHOUT_DOCUMENTS_FORBIDDEN"]

  async def test_the_held_documents(self, work: Work) -> None:
    await work.document(admission_state="held")
    await work.document()
    await work.document(admission_state="held", company_id=OTHER)
    assert await count(work, "count_held_documents") == 1

  async def test_the_recent_unbooked_documents_the_model_could_not_name(self, work: Work) -> None:
    async def classified(document: dict[str, Any] | None = None, **columns: Any) -> None:
      row = {"doc_type": "invoice", "confidence": 0.9, "relevance": "relevant", "decided_by": "model"}
      await work.insert("document_classifications", document_id=await work.document(**(document or {})), **{**row, **columns})

    await classified(doc_type="other")
    await classified(confidence=0.59)
    await classified({"created_at": ago(59)}, doc_type="other")
    # Typed history is not a to-do.
    await classified({"created_at": ago(61)}, doc_type="other")
    await classified()
    await classified(confidence=0.6)
    await classified(doc_type="other", is_current=False)
    await classified(doc_type="other", decided_by="human")
    await classified(doc_type="other", relevance="ask")
    await classified({"journal_entry_id": str(uuid4())}, doc_type="other")
    await classified({"journal_entry_line_id": str(uuid4())}, doc_type="other")
    await classified(doc_type="other", company_id=OTHER)
    assert await count(work, "count_unclassified_documents") == 3

  async def test_the_extractions_with_a_field_to_settle(self, work: Work) -> None:
    columns: dict[str, Any]
    for columns in ({"review_fields": ["total"]}, {"review_fields": []}, {"review_fields": ["total"], "is_current": False}):
      row = {"activity_id": str(uuid4()), "schema_type": "invoice", "schema_version": 1, "pass": "consensus", "payload": {}}
      await work.insert("document_extractions", document_id=await work.document(), **row, **columns)
    assert await count(work, "count_document_field_reviews") == 1

  async def test_the_open_findings_and_the_payments_that_never_came(self, work: Work) -> None:
    for status in ("open", "dismissed"):
      await work.insert("arkiv_findings", kind="document_stuck", key=status, severity="info", subject_kind="document", status=status)
    assert await count(work, "count_arkiv_findings") == 1
    for status in ("missed", "expected"):
      await work.insert("agreement_obligations", agreement_id=str(uuid4()), kind="payment", due_on="2026-05-01", amount=100, status=status)
    assert await count(work, "count_missed_agreement_payments") == 1


class TestSupplierInvoicesAwaitingApproval:
  async def attests(self, work: Work, *, method: str | None = "accrual", policy: bool | None = True) -> None:
    await work.session.execute(text("DELETE FROM company_attest_policies"))
    await work.session.execute(text("DELETE FROM company_settings"))
    if method:
      await work.settings(accounting_method=method)
    if policy is not None:
      await work.insert("company_attest_policies", enabled=policy, attesters=[str(work.user_id)])

  async def test_counts_the_invoices_the_pages_offer_attestera_on(self, work: Work) -> None:
    await self.attests(work)
    offered = 0
    for status in ("registered", "overdue", "approved", "partially_paid", "paid", "credited"):
      for approved_at in (None, LATER):
        await work.supplier_invoice(status=status, approved_at=approved_at)
        offered += can_approve_supplier_invoice({"status": status, "approved_at": approved_at})
    # A credit note is a reversal, nothing to attest: a CHECK keeps one out of the statuses that wait for payment.
    await work.supplier_invoice(status="credited", is_credit_note=True)
    await work.supplier_invoice(company_id=OTHER)
    assert offered == 2
    assert await count(work, "count_supplier_invoices_awaiting_approval") == 2

  async def test_counts_nothing_without_an_attest_step(self, work: Work) -> None:
    await work.supplier_invoice()
    for method, policy, expected in (("cash", True, 0), ("accrual", None, 0), ("accrual", False, 0), ("accrual", True, 1), (None, True, 1)):
      await self.attests(work, method=method, policy=policy)
      assert await count(work, "count_supplier_invoices_awaiting_approval") == expected, (method, policy)

  @pytest.mark.parametrize("table", ["supplier_invoices", "company_settings", "company_attest_policies"])
  async def test_a_failed_read_counts_nothing(self, work: Work, worklist_log: LogLines, table: str) -> None:
    await self.attests(work)
    await work.supplier_invoice()
    async with work.unreadable(f"FROM {table}"):
      assert await count(work, "count_supplier_invoices_awaiting_approval") == 0
    assert [message for message, _ in worklist_log.errors] == ["worklist count failed: supplier_invoice_approval"]


class TestDeadlinesAndOperations:
  async def test_the_open_deadlines_that_need_action_or_are_late(self, work: Work) -> None:
    async def deadline(status: str, **columns: Any) -> None:
      row = {"title": "Moms", "due_date": "2026-05-12", "deadline_type": "tax", "priority": "normal", "source": "system", "is_completed": False}
      await work.insert("deadlines", **{**row, "status": status, **columns})

    await deadline("action_needed")
    await deadline("overdue")
    await deadline("upcoming")
    await deadline("overdue", is_completed=True)
    await deadline("overdue", dismissed_at=LATER)
    await deadline("overdue", company_id=OTHER)
    assert await count(work, "count_deadlines_needing_action") == 2

  async def test_the_operations_to_review_but_not_the_daily_batches_or_the_suggestions(self, work: Work) -> None:
    async def operation(**columns: Any) -> None:
      row = {"operation_type": "categorize_transaction", "title": "Förslag", "params": {}, "status": "pending", "actor_type": "agent_chat"}
      await work.insert("pending_operations", **{**row, **columns})

    await operation()
    await operation(actor_type="cron")
    await operation(actor_type="system")
    await operation(status="committed")
    await operation(operation_type="collections_daily_batch", actor_type="cron")
    await operation(operation_type="reminder_daily_batch", actor_type="cron")
    await operation(company_id=OTHER)
    assert await count(work, "count_pending_operations") == 2


class TestPeppol:
  async def test_the_invoices_whose_latest_delivery_failed(self, work: Work) -> None:
    customer = await work.customer()

    async def delivery(invoice_id: str, status: str, days: int) -> None:
      row = {"recipient_scheme": "0007", "recipient_identifier": "5566778899", "customization_id": "c", "profile_id": "p", "filename": "f.xml"}
      xml = {"xml_payload": "<x/>", "xml_sha256": "0" * 64, "retention_expires_at": "2040-01-01"}
      await work.insert("peppol_deliveries", invoice_id=invoice_id, status=status, created_at=ago(days), **row, **xml)

    failed, unrouted, arrived = [await work.owed(customer, f"F{n}", 100) for n in range(3)]
    await delivery(failed, "failed", 1)
    await delivery(unrouted, "no_route", 1)
    await delivery(arrived, "failed", 2)
    await delivery(arrived, "submission_accepted", 1)
    async with as_user(work.session, work.user_id):
      assert await count(work, "count_failed_peppol_deliveries") == 2


def item(kind: str, invoice_id: str, case_id: str | None = None) -> dict[str, Any]:
  return {"kind": kind, "invoice_id": invoice_id, "case_id": case_id}


class TestCollections:
  async def case(self, work: Work, **columns: Any) -> str:
    row = {"connection_id": str(uuid4()), "origin": "handover", "start_step": "reminder", "stage": "awaiting_decision", "claim_amount": 100, "bank_check": {}}
    return await work.insert("collection_cases", **{"invoice_id": str(uuid4()), **row, **columns})

  async def removed(self, work: Work, batch: str, kind: str, invoice_id: str) -> None:
    await work.insert("collection_batch_removals", pending_operation_id=batch, invoice_id=invoice_id, kind=kind, removed_by=str(work.user_id))

  async def work_of(self, work: Work) -> CollectionWork:
    return await count(work, "count_collection_decisions_and_batch")

  async def test_the_batchs_items_less_those_taken_out(self, work: Work) -> None:
    first, second, third = [str(uuid4()) for _ in range(3)]
    batch = await work.batch("collections_daily_batch", item("open", first), item("open", second), item("start", third))
    await self.removed(work, batch, "start", third)
    # Taken out of another step: the item stays.
    await self.removed(work, batch, "start", first)
    assert await self.work_of(work) == CollectionWork(0, 2)

  async def test_a_decision_the_batch_proposes_counts_in_the_batch_until_it_is_taken_out(self, work: Work) -> None:
    proposed, _outside = await self.case(work), await self.case(work)
    await self.case(work, stage="reminder")
    await self.case(work, is_open=False, closed_at=LATER)
    await self.case(work, company_id=OTHER)
    assert await self.work_of(work) == CollectionWork(2, 0)
    invoice = str(uuid4())
    batch = await work.batch("collections_daily_batch", item("open", str(uuid4())), item("approve_step", invoice, proposed))
    assert await self.work_of(work) == CollectionWork(1, 2)
    await self.removed(work, batch, "approve_step", invoice)
    assert await self.work_of(work) == CollectionWork(2, 1)

  async def test_each_read_fails_on_its_own(self, work: Work, worklist_log: LogLines) -> None:
    case = await self.case(work)
    await work.batch("collections_daily_batch", item("approve_step", str(uuid4()), case))
    for needle, expected, category in (
      ("FROM collection_cases", CollectionWork(0, 1), "collection_decision"),
      ("FROM pending_operations", CollectionWork(1, 0), "collection_batch_ready"),
      # Without the removals the batch cannot be counted, and its decisions stay on their own row.
      ("FROM collection_batch_removals", CollectionWork(1, 0), "collection_batch_ready"),
    ):
      worklist_log.errors.clear()
      async with work.unreadable(needle):
        assert await self.work_of(work) == expected
      assert [message for message, _ in worklist_log.errors] == [f"worklist count failed: {category}"]

  async def test_the_reminders_of_the_batch_less_those_taken_out(self, work: Work, worklist_log: LogLines) -> None:
    assert await count(work, "count_reminder_batch_ready") == 0
    invoices = [str(uuid4()) for _ in range(3)]
    batch = await work.batch("reminder_daily_batch", *[{**item("reminder", i), "level": 1, "bank": "fresh"} for i in invoices])
    await self.removed(work, batch, "reminder", invoices[2])
    assert await count(work, "count_reminder_batch_ready") == 2
    async with work.unreadable("FROM collection_batch_removals"):
      assert await count(work, "count_reminder_batch_ready") == 0
    assert [fields["reason"] for _, fields in worklist_log.errors] == ["boom"]

  async def test_the_payouts_and_collected_payments_still_to_book(self, work: Work) -> None:
    for status in ("received", "needs_mapping", "failed"):
      row = {"connection_id": str(uuid4()), "provider_settlement_ref": status, "payment_date": "2026-02-01", "amount": 100, "currency": "SEK"}
      reason = {"needs_mapping_reason": "fee"} if status == "needs_mapping" else {}
      await work.insert("collection_settlements", status=status, provider_status_ok=True, **row, **reason)
    for status in ("pending", "needs_review", "ignored"):
      paid = {"provider_payment_ref": status, "paid_at": "2026-02-01", "capital_paid": 100, "total": 100}
      reason = {} if status == "pending" else {"review_reason": "excess" if status == "needs_review" else "twin"}
      await work.insert("collection_collected_payments", case_id=str(uuid4()), invoice_id=str(uuid4()), status=status, **paid, **reason)
    assert await count(work, "count_collection_settlements_to_book") == 2
    assert await count(work, "count_collected_payments_to_book") == 2

  async def test_the_cases_to_look_at_count_a_row_for_each_reason(self, work: Work) -> None:
    customer = await work.customer()
    await self.case(work, invoice_id=await work.owed(customer, "1", 100), stage="reminder")
    await self.case(work, invoice_id=await work.owed(customer, "2", 100), stage="reminder", sync_error="timeout", outstanding_mismatch=1)
    assert await count(work, "count_collection_attention") == 2


class TestReconciliationDue:
  """Today is 2026-08-23: what is not signed off through 2026-07-31 is due."""

  async def signed(self, work: Work, key: str, through: str, *, reopened: bool = False) -> None:
    again = {"reopened_at": LATER, "reopened_by": str(work.user_id)} if reopened else {}
    await work.insert("account_reconciliations", account_key=key, through_date=through, signed_by=str(work.user_id), **again)

  async def account(self, work: Work, ledger: str, iban: str | None, **columns: Any) -> str:
    row = {"currency": "SEK", "enabled": True, "is_primary": False, "source": "manual", "created_at": "2026-01-01T00:00:00+00:00"}
    return await work.insert("cash_accounts", ledger_account=ledger, iban=iban, **{**row, **columns})

  async def due(self, work: Work) -> int:
    return await count(work, "count_reconciliation_due", NOW)

  async def test_nothing_is_due_for_a_company_that_never_signed_anything_off(self, work: Work) -> None:
    await self.account(work, "1930", "SE1")
    assert await self.due(work) == 0

  async def test_the_accounts_without_a_standing_sign_off_through_last_month(self, work: Work) -> None:
    covered, reopened = await self.account(work, "1930", "SE1", is_primary=True), await self.account(work, "1940", "SE2")
    await self.account(work, "1950", "SE3", enabled=False)
    # Reconnected: the same account again, counted once.
    await self.account(work, "1941", "SE2", created_at="2026-07-01T00:00:00+00:00")
    await self.signed(work, f"bank:{covered}", "2026-07-31")
    await self.signed(work, f"bank:{reopened}", "2026-07-31", reopened=True)
    await self.signed(work, "skattekonto", "2026-06-30")
    # No skattekonto row yet, so no skattekonto to reconcile.
    assert await self.due(work) == 1
    await TestSkattekontoRows().row(work, "2026-05-12")
    assert await self.due(work) == 2

  async def test_a_reconnected_account_is_the_row_with_posted_lines(self, work: Work) -> None:
    left, kept = await self.account(work, "1940", "SE2"), await self.account(work, "1941", "SE2", created_at="2026-07-01T00:00:00+00:00")
    await work.verifikat("2026-05-01", ("1941", 100, 0), ("3001", 0, 100))
    await self.signed(work, f"bank:{left}", "2026-07-31")
    assert await self.due(work) == 1
    await self.signed(work, f"bank:{kept}", "2026-07-31")
    assert await self.due(work) == 0


LENGTHS: list[tuple[str, str, Any, int]] = [
  ("count_suggested_matches", "list_suggested_matches", [{}, {}], 2),
  ("count_bank_switch_due", "list_bank_switch_due", [{}, {}], 2),
  ("count_expense_payouts_due", "list_expense_payouts_due", [{}], 1),
  ("count_supplier_payee_changes_due", "list_supplier_payee_changes_due", [{}], 1),
  ("count_payments_failed_due", "list_payments_failed_due", [{}, {}, {}], 3),
  ("count_attested_to_pay_due", "list_attested_to_pay_due", {"count": 4}, 4),
  ("count_attested_to_pay_due", "list_attested_to_pay_due", None, 0),
  ("count_payments_to_sign_due", "list_payments_to_sign_due", {"count": 2}, 2),
  ("count_payments_to_sign_due", "list_payments_to_sign_due", None, 0),
  ("count_payments_verification_due", "list_payments_verification_due", {"state": "expired"}, 1),
  ("count_payments_verification_due", "list_payments_verification_due", None, 0),
  ("count_skattekonto_payment_due", "list_skattekonto_payment_due", {"amount": 1}, 1),
  ("count_skattekonto_payment_due", "list_skattekonto_payment_due", None, 0),
]


@pytest.mark.parametrize(("name", "reads", "answer", "expected"), LENGTHS)
async def test_the_count_of_a_list_is_what_the_list_shows(monkeypatch: pytest.MonkeyPatch, name: str, reads: str, answer: Any, expected: int) -> None:
  asked: list[Any] = []

  async def read(*args: Any) -> Any:
    asked.append(args)
    return answer

  monkeypatch.setattr(categories, reads, read)
  counted: Callable[..., Awaitable[int]] = getattr(categories, name)
  assert await counted("session", "company") == expected
  assert asked[0][:2] == ("session", "company")
  if name == "count_suggested_matches":
    assert asked == [("session", "company", 200)]
