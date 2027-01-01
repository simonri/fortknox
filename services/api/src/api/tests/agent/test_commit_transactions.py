"""Approved bank transactions: categorized, ignored, created, reopened and given their underlag. Ports of
src/lib/pending-operations/__tests__/{create-transaction-ingest,set-inbox-purchase-category-executor,commit-bulk-book-dimensions,
commit-bulk-book-duplicate}.test.ts, of the categorize_transaction, create_transaction and attach_document_to_transaction parts of
executors.test.ts, and of what uncategorize-executor.engine-input.test.ts holds the storno to."""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.agent.pending.commit import transactions
from api.agent.pending.reject import reject_pending_operations
from api.common.db import DBContext, set_session_context
from api.common.structured_errors import get_error_entry
from api.reconciliation import db
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls, insert_row, scalars
from api.tests.fixtures.pg import insert_cash_account

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"


class TestCategorize:
  PARAMS = {"transaction_id": "tx-1", "category": "expense_software", "vat_treatment": "reverse_charge"}

  @pytest.fixture
  def core(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    core = Calls({"data": {"journal_entry_id": "je-1"}})
    monkeypatch.setattr(transactions, "categorize_matched_transaction", core)
    return core

  async def opts(self, world: CommitWorld, core: Calls, **params: Any) -> dict[str, Any]:
    await world.done("categorize_transaction", {**self.PARAMS, **params})
    return core.seen[-1][0][4]

  async def test_hands_the_core_what_was_staged(self, world: CommitWorld, core: Calls) -> None:
    opts = await self.opts(world, core, dimensions={"6": "P1"}, account_override="5420", reverse_charge_kind="eu_services", vat_amount=12.5, notes="Lunch")
    assert (opts["category"], opts["vatTreatment"], opts["reverseChargeKind"]) == ("expense_software", "reverse_charge", "eu_services")
    assert (opts["dimensions"], opts["accountOverride"], float(opts["vatAmount"]), opts["notes"]) == ({"6": "P1"}, "5420", 12.5, "Lunch")

  async def test_what_was_not_staged_or_is_no_dimension_bag_is_absent(self, world: CommitWorld, core: Calls) -> None:
    opts = await self.opts(world, core, account_override=None, dimensions={"6": ["P1"]}, notes="  ")
    assert [opts[name] for name in ("dimensions", "accountOverride", "reverseChargeKind", "notes", "vatAmount")] == [None] * 5
    assert opts["allowDuplicate"] is False
    assert "reverseChargeBoxParam" not in opts

  @pytest.mark.parametrize(
    "bad", [{"account_override": "54"}, {"account_override": 5420}, {"reverse_charge_kind": "import_goods"}, {"reverse_charge_box_param": "underlag"}]
  )
  async def test_refuses_a_malformed_stored_choice_loudly(self, world: CommitWorld, core: Calls, bad: dict[str, Any]) -> None:
    approved = await world.approve("categorize_transaction", {**self.PARAMS, **bad})
    assert approved.refusal == (400, None, "rejected")
    assert next(iter(bad)) in approved.result["error"]
    assert core.seen == []

  async def test_books_the_row(self, world: CommitWorld) -> None:
    await world.chart("1930", "2641", "5420")
    row = await world.transaction(-1250, description="Programvara", merchant_name="Programvara AB")
    data = await world.done("categorize_transaction", {"transaction_id": row, "category": "expense_software", "vat_treatment": "standard_25"})
    assert await world.lines(data["journal_entry_id"]) == {"1930": -1250, "2641": 250, "5420": 1000}
    assert str((await world.row("transactions", row))["journal_entry_id"]) == data["journal_entry_id"]


class TestUncategorize:
  async def test_reverses_the_verifikat_and_opens_the_row(self, world: CommitWorld) -> None:
    await world.chart("1930", "2641", "5420")
    row = await world.transaction(-1250, description="Programvara")
    entry = (await world.done("categorize_transaction", {"transaction_id": row, "category": "expense_software", "vat_treatment": "standard_25"}))[
      "journal_entry_id"
    ]
    data = await world.done("uncategorize_transaction", {"transaction_id": row, "journal_entry_id": entry})
    assert data == {"transaction_id": row, "reversed_journal_entry_id": entry}
    reopened = await world.row("transactions", row)
    assert (reopened["journal_entry_id"], reopened["category"], reopened["is_business"]) == (None, None, None)
    storno = await scalars(world.session, "SELECT id::text FROM journal_entries WHERE reverses_id = CAST(:id AS uuid)", id=entry)
    assert await world.lines(storno[0]) == {"1930": 1250, "2641": -250, "5420": -1000}

  async def test_a_locked_year_leaves_the_row_booked(self, world: CommitWorld) -> None:
    row = await world.transaction(-100)
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    await world.lock()
    approved = await world.approve("uncategorize_transaction", {"transaction_id": row, "journal_entry_id": entry})
    assert approved.row["status"] == "rejected"
    assert await world.count("journal_entries") == 1
    assert (await world.approve("uncategorize_transaction", {"transaction_id": row})).refusal == (400, None, "rejected")


class TestIgnore:
  async def test_ignores_an_open_row_and_refuses_a_booked_one(self, world: CommitWorld) -> None:
    row = await world.transaction()
    assert await world.done("ignore_transaction", {"transaction_id": row, "ignored": True}) == {"transaction_id": row, "is_ignored": True, "changed": True}
    assert (await world.row("transactions", row))["is_ignored"] is True
    booked = await world.transaction(-50)
    await world.chart("1930", "5420")
    await world.done("categorize_transaction", {"transaction_id": booked, "category": "expense_software"})
    assert (await world.approve("ignore_transaction", {"transaction_id": "nej", "ignored": True})).refusal == (400, None, "rejected")
    assert (await world.approve("ignore_transaction", {"transaction_id": booked, "ignored": True})).refusal == (409, "TX_IGNORE_ALREADY_BOOKED", "rejected")

  async def test_ignores_the_pinned_rows_still_open(self, world: CommitWorld) -> None:
    account = await insert_cash_account(world.session, world.company, "1930", is_primary=True)
    rows = [await world.transaction(-10 * n, date(2026, 2, n), cash_account_id=account) for n in (1, 2)]
    booked = await world.transaction(-50, date(2026, 2, 3), cash_account_id=account)
    await world.chart("1930", "5420")
    await world.done("categorize_transaction", {"transaction_id": booked, "category": "expense_software"})
    selection = {"cash_account_id": str(account), "before_date": "2026-03-01", "ignored": True}
    data = await world.done("ignore_transaction", {**selection, "transaction_ids": [*rows, booked]})
    assert data == {"is_ignored": True, "changed_count": 2, "skipped_count": 1}


class TestCreateTransaction:
  ROW = {"date": "2026-06-15", "description": " Kaffe ", "amount": -45, "currency": "SEK"}
  CREATED = "SELECT row_to_json(t) FROM transactions t WHERE id = CAST(:id AS uuid)"

  async def create(self, world: CommitWorld, **params: Any) -> dict[str, Any]:
    data = await world.done("create_transaction", {**self.ROW, **params})
    return {**(await scalars(world.session, self.CREATED, id=data["transaction_id"]))[0], "answered_account": data["cash_account_id"]}

  @pytest.fixture
  def rate(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    rate = Calls(None)
    monkeypatch.setattr(transactions, "fetch_exchange_rate", rate)
    return rate

  async def test_stores_the_staged_fields_through_ingest_unbooked(self, world: CommitWorld) -> None:
    row = await self.create(world, external_id="bank-77")
    assert (row["date"], row["description"], row["amount"], row["currency"]) == ("2026-06-15", "Kaffe", -45, "SEK")
    assert (row["external_id"], row["import_source"], row["journal_entry_id"], row["category"]) == ("bank-77", "mcp", None, "uncategorized")

  async def test_a_row_without_an_external_id_gets_the_operations(self, world: CommitWorld) -> None:
    approved = await world.approve("create_transaction", self.ROW)
    row = await world.row("transactions", approved.data["transaction_id"])
    assert row["external_id"] == f"mcp:{approved.id}"

  async def test_binds_the_manual_account_of_the_ledger_account(self, world: CommitWorld) -> None:
    row = await self.create(world, ledger_account="1940")
    account = await world.row("cash_accounts", row["cash_account_id"])
    assert (row["answered_account"], account["ledger_account"], account["source"]) == (row["cash_account_id"], "1940", "manual")

  async def test_refuses_an_account_in_another_currency_as_one_to_stage_again(self, world: CommitWorld) -> None:
    await insert_cash_account(world.session, world.company, "1940", currency="EUR")
    approved = await world.approve("create_transaction", {**self.ROW, "ledger_account": "1940"})
    assert (approved.result["status"], approved.refusal) == ("rejected", (409, "CASH_ACCOUNT_CURRENCY_MISMATCH", "rejected"))
    assert approved.result["error"].startswith("Bankkontot på 1940 är i EUR, men transaktionen är i SEK.")
    assert await world.count("transactions") == 0

  async def test_any_other_account_failure_stays_a_failure(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transactions, "ensure_manual_cash_account", Calls(RuntimeError("connection reset")))
    approved = await world.approve("create_transaction", {**self.ROW, "ledger_account": "1940"})
    assert (approved.result["status"], approved.refusal, approved.result["error"]) == ("failed", (500, None, "rejected"), "connection reset")

  @pytest.mark.parametrize(("how", "status"), [({"keep_fixable_refusals": True}, "pending"), ({"commit_method": "bulk_accept"}, "rejected")])
  async def test_a_turned_off_invoice_payee_waits_in_the_app_only(self, world: CommitWorld, how: dict[str, Any], status: str) -> None:
    await insert_row(
      world.session, "cash_accounts", company_id=world.company, ledger_account="1940", name="Bank", currency="SEK", enabled=False, invoice_payee=True
    )
    approved = await world.approve("create_transaction", {**self.ROW, "ledger_account": "1940"}, **how)
    assert approved.refusal == (409, "CASH_ACCOUNT_DISABLED_PAYEE", status)
    assert approved.data == {"ledger_account": "1940"}
    assert await world.count("transactions") == 0

  async def test_a_company_card_is_bound_and_never_created(self, world: CommitWorld) -> None:
    approved = await world.approve("create_transaction", {**self.ROW, "ledger_account": "2890"})
    assert (approved.refusal, "add the card under Konton" in approved.result["error"]) == ((400, None, "rejected"), True)
    card = str(
      await insert_row(
        world.session, "cash_accounts", company_id=world.company, ledger_account="2890", name="Kort", currency="SEK", kind="card", source="manual"
      )
    )
    assert (await self.create(world, ledger_account="2890"))["cash_account_id"] == card
    assert await world.count("cash_accounts") == 1

  async def test_settles_on_the_default_account_in_the_rows_currency(self, world: CommitWorld, rate: Calls) -> None:
    sek = str(await insert_cash_account(world.session, world.company, "1930", is_primary=True))
    eur = str(await insert_cash_account(world.session, world.company, "1931", currency="EUR"))
    rate.result = {"rate": 11.5, "date": "2026-06-15"}
    assert (await self.create(world))["cash_account_id"] == sek
    assert (await self.create(world, currency="EUR", description="Hotell"))["cash_account_id"] == eur
    # A second enabled account in kronor: the primary keeps the rows.
    await insert_cash_account(world.session, world.company, "1940")
    assert (await self.create(world, description="Te"))["cash_account_id"] == sek

  async def test_names_the_stored_row_of_a_movement_it_already_holds(self, world: CommitWorld) -> None:
    first = await self.create(world, external_id="bank-77")
    approved = await world.approve("create_transaction", {**self.ROW, "external_id": "bank-77"})
    assert approved.refusal == (409, "TX_CREATE_DUPLICATE", "rejected")
    assert first["id"] in approved.result["error"] or "bank-77" in approved.result["error"]
    assert await world.count("transactions") == 1

  async def test_refuses_a_foreign_row_without_a_rate_before_any_account(self, world: CommitWorld, rate: Calls) -> None:
    approved = await world.approve("create_transaction", {**self.ROW, "currency": "EUR", "ledger_account": "1940"})
    assert approved.refusal == (400, None, "rejected")
    assert "ingen växelkurs kunde hämtas för 2026-06-15" in approved.result["error"]
    assert (await world.count("transactions"), await world.count("cash_accounts")) == (0, 0)

  async def test_a_rate_that_cannot_be_fetched_right_now_keeps_it_pending(self, world: CommitWorld, rate: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transactions, "is_exchange_rate_temporarily_unavailable", lambda _currency: True)
    approved = await world.approve("create_transaction", {**self.ROW, "currency": "EUR"})
    assert approved.refusal == (503, "FX_RATE_TEMPORARILY_UNAVAILABLE", "pending")

  async def test_answers_the_database_when_ingest_stored_nothing(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transactions, "ingest_transactions", Calls({"transaction_ids": [], "first_error": {"message": "value too long"}}))
    approved = await world.approve("create_transaction", self.ROW)
    assert (approved.refusal, approved.result["error"]) == ((500, None, "rejected"), "value too long")

  @pytest.mark.parametrize("bad", [{"date": None}, {"description": " "}, {"amount": "abc"}, {"ledger_account": "1510"}])
  async def test_refuses_missing_fields_and_an_account_that_holds_no_cash(self, world: CommitWorld, bad: dict[str, Any]) -> None:
    assert (await world.approve("create_transaction", {**self.ROW, **bad})).refusal == (400, None, "rejected")


class TestAttachDocument:
  async def attach(self, world: CommitWorld, transaction: str, document: str) -> Any:
    return await world.approve("attach_document_to_transaction", {"transaction_id": transaction, "document_id": document})

  async def test_pins_the_document_and_matches_its_inbox_item(self, world: CommitWorld) -> None:
    row, document = await world.transaction(), await world.document()
    item = await world.inbox_item(document_id=document)
    assert (await self.attach(world, row, document)).result["status"] == "committed"
    assert str((await world.row("transactions", row))["document_id"]) == document
    assert str((await world.row("invoice_inbox_items", item))["matched_transaction_id"]) == row
    # Nothing was booked, so the document stays on no verifikat.
    assert (await world.row("document_attachments", document))["journal_entry_id"] is None

  async def test_refuses_an_unknown_row_and_a_row_whose_document_is_on_a_verifikat(self, world: CommitWorld) -> None:
    document = await world.document()
    assert (await self.attach(world, MISSING, document)).refusal[0] == 404
    held = await world.document(await world.voucher(("5410", 100, 0), ("1930", 0, 100)))
    row = await world.transaction(document_id=held)
    assert (await self.attach(world, row, document)).result["status"] == "rejected"
    assert str((await world.row("transactions", row))["document_id"]) == held

  async def test_moves_it_off_the_unbooked_row_that_held_it(self, world: CommitWorld) -> None:
    document = await world.document()
    other, row = await world.transaction(document_id=document), await world.transaction(-200)
    item = await world.inbox_item(document_id=document, matched_transaction_id=other)
    approved = await self.attach(world, row, document)
    assert approved.data["moved_from_transaction_ids"] == [other]
    assert (await world.row("transactions", other))["document_id"] is None
    assert str((await world.row("invoice_inbox_items", item))["matched_transaction_id"]) == row

  async def booked_row(self, world: CommitWorld, **columns: Any) -> tuple[str, str]:
    await world.chart("1930", "5420")
    row = await world.transaction(-100, **columns)
    return row, (await world.done("categorize_transaction", {"transaction_id": row, "category": "expense_software"}))["journal_entry_id"]

  async def test_refuses_to_take_it_off_a_booked_row(self, world: CommitWorld) -> None:
    document = await world.document()
    await self.booked_row(world, document_id=document)
    approved = await self.attach(world, await world.transaction(-200), document)
    assert (approved.result["status"], approved.result["http_status"]) == ("rejected", 409)

  async def test_joins_the_verifikat_the_row_was_booked_on_meanwhile(self, world: CommitWorld) -> None:
    row, entry = await self.booked_row(world)
    document = await world.document()
    item = await world.inbox_item(document_id=document)
    assert (await self.attach(world, row, document)).result["status"] == "committed"
    assert str((await world.row("document_attachments", document))["journal_entry_id"]) == entry
    assert str((await world.row("invoice_inbox_items", item))["created_journal_entry_id"]) == entry
    # Attached once more: nothing is left to do.
    assert (await self.attach(world, row, document)).result["status"] == "committed"

  async def test_a_locked_year_refuses_it_with_the_next_step(self, world: CommitWorld) -> None:
    row, entry = await self.booked_row(world)
    alone, moving = await world.document(), await world.document()
    other = await world.transaction(-200, document_id=moving)
    await world.lock()
    approved = await self.attach(world, row, moving)
    answer = get_error_entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert answer is not None
    assert (approved.refusal, approved.result["error"]) == ((400, "PERIOD_LOCKED", "rejected"), answer.message_sv)
    assert (approved.data["journal_entry_id"], approved.data["message_en"], "remediation" in approved.data) == (entry, answer.message_en, True)
    assert (await world.row("transactions", row))["document_id"] is None
    assert str((await world.row("transactions", other))["document_id"]) == moving
    # A document no other row holds is pinned; only the link to the verifikat is refused.
    assert (await self.attach(world, row, alone)).refusal == (409, "DOC_ATTACH_PERIOD_LOCKED", "rejected")
    assert str((await world.row("transactions", row))["document_id"]) == alone


class TestBulkBook:
  LINES = [{"account_number": "1930", "debit_amount": 200, "credit_amount": 0}, {"account_number": "3001", "debit_amount": 0, "credit_amount": 200}]

  @pytest_asyncio.fixture
  async def rows(self, world: CommitWorld) -> list[str]:
    await world.chart("1930", "3001")
    await world.settings(dimensions_enabled=True)
    return [await world.transaction(100) for _ in range(2)]

  def staged(self, rows: list[str], tag: dict[str, str] | None = None, **more: Any) -> dict[str, Any]:
    lines = [self.LINES[0], {**self.LINES[1], **({"dimensions": tag} if tag else {})}]
    return {"tx_ids": rows, "existing_journal_entry_id": None, "new_entry": {"description": "Dagskassa", "lines": lines}, **more}

  async def project(self, world: CommitWorld, **value: Any) -> tuple[str, str]:
    data = await world.done("create_dimension_value", {"sie_dim_no": 6, "code": "P1", "name": "Projekt 1"})
    if value:
      await world.execute("UPDATE dimension_values SET is_active = false WHERE id = CAST(:id AS uuid)", id=data["dimension_value_id"])
    (dimension,) = await scalars(world.session, "SELECT id::text FROM dimensions WHERE company_id = :c AND sie_dim_no = 6", c=world.company)
    return dimension, str(data["dimension_value_id"])

  async def test_refuses_a_tag_archived_since_the_staging(self, world: CommitWorld, rows: list[str]) -> None:
    await self.project(world, is_active=False)
    approved = await world.approve("bulk_book_transactions", self.staged(rows, {"6": "P1"}))
    assert approved.row["status"] == "rejected"
    assert await world.count("journal_entries") == 0

  async def test_a_rule_added_since_the_staging_holds(self, world: CommitWorld, rows: list[str]) -> None:
    dimension, value = await self.project(world)
    rule = await world.done("create_dimension_rule", {"account_number": "3001", "dimension_id": dimension, "rule_type": "required"})
    approved = await world.approve("bulk_book_transactions", self.staged(rows))
    assert (approved.row["status"], await world.count("journal_entries")) == ("rejected", 0)

    await world.done("delete_dimension_rule", {"account_dimension_rule_id": str(rule["rule"]["account_dimension_rule_id"])})
    default = {"account_number": "3001", "dimension_id": dimension, "rule_type": "default", "value_id": value}
    await world.done("create_dimension_rule", default)
    data = await world.done("bulk_book_transactions", self.staged(rows))
    tags = "SELECT dimensions ->> '6' FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid) AND account_number = '3001'"
    assert await scalars(world.session, tags, id=data["journal_entry_id"]) == ["P1"]

  async def test_rows_another_approval_booked_are_refused_forced_or_not(self, world: CommitWorld, rows: list[str]) -> None:
    await world.done("bulk_book_transactions", self.staged(rows))
    for force in (False, True):
      approved = await world.approve("bulk_book_transactions", self.staged(rows, allow_duplicate=force))
      assert approved.refusal == (409, "BULK_BOOK_TX_ALREADY_BOOKED", "rejected")
    assert await world.count("journal_entries") == 1


@pytest.mark.needs_stub("operation:set_inbox_purchase_category")
class TestPurchaseCategory:
  CODE = "expense.telecom.mobile"
  READING = {"supplier": {"name": "Telia Company AB"}, "lineItems": []}

  async def item(self, world: CommitWorld, supplier: str | None, **columns: Any) -> str:
    return await world.inbox_item(extracted_data=self.READING, matched_supplier_id=supplier, **columns)

  async def supplier(self, world: CommitWorld, name: str = "Telia Company AB") -> str:
    values = {"company_id": world.company, "user_id": world.tenant.user_id, "supplier_type": "swedish_business"}
    return await insert_row(world.session, "suppliers", name=name, **values)

  async def test_stores_the_choice_and_the_suppliers_instruction(self, world: CommitWorld) -> None:
    supplier = await self.supplier(world)
    item = await self.item(world, supplier)
    approved = await world.approve(
      "set_inbox_purchase_category", {"inbox_item_id": item, "code": self.CODE, "every_time": True, "expected_supplier_id": supplier}
    )
    assert approved.data["inbox_item_id"] == item
    chosen = approved.data["purchase_category"]
    assert (chosen["code"], chosen["source"], chosen["level"]) == (self.CODE, "person", "Ditt val")
    assert (await world.row("suppliers", supplier))["default_purchase_category"] == self.CODE
    stored = (await world.row("invoice_inbox_items", item))["extracted_data"]
    assert (stored["supplier"], stored["purchaseCategory"]["set_via"]) == (self.READING["supplier"], "approval")
    # No verifikat was posted, so there is no receipt.
    assert await world.count("suggestion_log") == 0

  async def test_without_every_time_the_supplier_is_left_alone(self, world: CommitWorld) -> None:
    supplier = await self.supplier(world)
    await world.done("set_inbox_purchase_category", {"inbox_item_id": await self.item(world, supplier), "code": self.CODE})
    assert (await world.row("suppliers", supplier))["default_purchase_category"] is None

  async def test_refuses_an_item_that_changed_since_the_staging(self, world: CommitWorld) -> None:
    supplier, other = await self.supplier(world), await self.supplier(world, "Tele2")
    item = await self.item(world, other)
    params = {"inbox_item_id": item, "code": self.CODE, "every_time": True}
    approved = await world.approve("set_inbox_purchase_category", {**params, "expected_supplier_id": supplier})
    assert (approved.result["status"], approved.result["code"]) == ("rejected", "INBOX_ITEM_SUPPLIER_CHANGED")
    assert approved.data == {"expected_supplier_id": supplier, "matched_supplier_id": other}
    booked = await self.item(world, supplier, created_supplier_invoice_id=await world.supplier_invoice())
    approved = await world.approve("set_inbox_purchase_category", {**params, "inbox_item_id": booked})
    assert (approved.result["status"], approved.result["code"]) == ("rejected", "INBOX_ITEM_EDIT_LOCKED")
    stored = await db.rows(
      world.session, "SELECT extracted_data ? 'purchaseCategory' AS chosen FROM invoice_inbox_items WHERE company_id = :c", {"c": world.company}
    )
    assert [row["chosen"] for row in stored] == [False, False]
    assert await world.count("suppliers", "default_purchase_category IS NOT NULL") == 0

  async def test_validates_the_staged_code_again(self, world: CommitWorld) -> None:
    approved = await world.approve("set_inbox_purchase_category", {"inbox_item_id": await self.item(world, None), "code": "not.a.code"})
    assert approved.result["code"] == "VALIDATION_ERROR"

  async def test_a_rejection_writes_nothing_on_the_item(self, world: CommitWorld) -> None:
    item = await self.item(world, await self.supplier(world))
    operation = await world.stage("set_inbox_purchase_category", {"inbox_item_id": item, "code": self.CODE, "every_time": True})
    request = {"companyId": world.company, "ids": [operation], "category": "wrong_category", "channel": "app"}
    await reject_pending_operations(world.session, {**request, "actor": {"userId": str(world.tenant.user_id), "type": "user"}})
    row = await world.read(operation)
    assert (row["status"], row["rejection_category"]) == ("rejected", "wrong_category")
    assert "purchaseCategory" not in (await world.row("invoice_inbox_items", item))["extracted_data"]


class TestDuplicateGuard:
  """A bank row whose movement a verifikat already books (commit-duplicate-guard.test.ts)."""

  async def pair(self, world: CommitWorld) -> tuple[dict[str, Any], str]:
    await world.chart("1930", "2641", "5420")
    entry = await world.voucher(("5420", 500, 0), ("1930", 0, 500), day="2026-06-01", description="Programvara")
    row = await world.transaction(-500, date(2026, 6, 1), description="Programvara")
    return {"transaction_id": row, "category": "expense_software", "vat_treatment": "exempt"}, entry

  async def dismissals(self, world: CommitWorld) -> int:
    return await world.count("processing_history", "event_type = 'BankTransactionDuplicateDismissed'")

  async def test_the_proposal_is_consumed_unless_the_app_answers_duplicates_itself(self, world: CommitWorld) -> None:
    params, entry = await self.pair(world)
    approved = await world.approve("categorize_transaction", params)
    assert (approved.result["http_status"], approved.row["status"], await world.count("journal_entries")) == (409, "rejected", 1)
    asked = await world.approve("categorize_transaction", params, duplicate_review={})
    assert (asked.row["status"], entry in str(asked.result)) == ("pending", True)
    other = await world.approve("categorize_transaction", params, duplicate_review={"expected_journal_entry_id": str(uuid4())})
    assert (other.row["status"], await world.count("journal_entries")) == ("pending", 1)

  async def test_booked_over_the_candidate_the_person_looked_at(self, world: CommitWorld) -> None:
    params, entry = await self.pair(world)
    before = await self.dismissals(world)
    await world.done("categorize_transaction", params, duplicate_review={"expected_journal_entry_id": entry})
    assert (await world.count("journal_entries"), await self.dismissals(world) > before) == (2, True)

  async def test_a_staged_override_books_and_is_recorded_only_over_a_duplicate(self, world: CommitWorld) -> None:
    params, _ = await self.pair(world)
    before = await self.dismissals(world)
    await world.done("categorize_transaction", {**params, "allow_duplicate": True})
    recorded = await self.dismissals(world)
    lone = await world.transaction(-77, date(2026, 3, 3), description="Ensam")
    await world.done("categorize_transaction", {**params, "transaction_id": lone, "allow_duplicate": True})
    assert (recorded > before, await self.dismissals(world)) == (True, recorded)


class TestLinkToVerifikat:
  """link_transaction_journal_entry, a registered operation (link-transaction-journal-entry.test.ts)."""

  async def test_anchors_the_row_and_books_nothing(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 100, 0), ("1930", 0, 100))
    row = await world.transaction(-100)
    # The old shape carried invoice_id: null.
    data = await world.done("link_transaction_journal_entry", {"transaction_id": row, "journal_entry_id": entry, "invoice_id": None})
    assert (str(data["journal_entry_id"]), data["invoice_id"], await world.count("journal_entries")) == (entry, None, 1)
    assert str((await world.row("transactions", row))["journal_entry_id"]) == entry

  async def test_settles_the_invoice_against_the_same_verifikat(self, world: CommitWorld) -> None:
    invoice = await world.invoice(remaining_amount=1250)
    entry = await world.voucher(("1930", 1250, 0), ("1510", 0, 1250))
    row = await world.transaction(1250)
    data = await world.done("link_transaction_journal_entry", {"transaction_id": row, "journal_entry_id": entry, "invoice_id": invoice})
    assert (data["invoice_status"], float(data["remaining_amount"])) == ("paid", 0)
    assert (await world.row("invoices", invoice))["status"] == "paid"

  async def test_refuses_a_linked_row_an_unknown_one_and_a_credit_note(self, world: CommitWorld) -> None:
    entry = await world.voucher(("1930", 1250, 0), ("1510", 0, 1250))
    row = await world.transaction(1250)
    credit = await world.invoice(-1250, credited_invoice_id=await world.invoice(invoice_number="F-1"), invoice_number="K-1", remaining_amount=-1250)
    params = {"transaction_id": row, "journal_entry_id": entry}
    assert (await world.approve("link_transaction_journal_entry", {**params, "invoice_id": credit})).row["status"] == "rejected"
    assert (await world.row("transactions", row))["journal_entry_id"] is None
    assert (await world.approve("link_transaction_journal_entry", {**params, "transaction_id": str(uuid4())})).result["http_status"] == 404
    assert (await world.approve("link_transaction_journal_entry", {"journal_entry_id": entry})).refusal[0::2] == (400, "rejected")
    await world.done("link_transaction_journal_entry", params)
    rival = await world.voucher(("1930", 1250, 0), ("1510", 0, 1250))
    again = await world.approve("link_transaction_journal_entry", {**params, "journal_entry_id": rival})
    assert (again.row["status"], str((await world.row("transactions", row))["journal_entry_id"])) == ("rejected", entry)


class TestMatchBatch:
  """match_batch_allocate, a registered operation (match-batch-allocate.test.ts)."""

  async def batch(self, world: CommitWorld, **params: Any) -> dict[str, Any]:
    await set_session_context(world.session, DBContext(user_id=world.tenant.user_id, company_id=world.tenant.company_id, actor_type="user"))
    await world.chart("1510", "1930", "2611", "3001")
    invoices = []
    for number in ("F-1", "F-2"):
      entry = await world.voucher(("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
      invoices.append(await world.invoice(invoice_number=number, journal_entry_id=entry, remaining_amount=1250))
    row = await world.transaction(2000, date(2026, 6, 10))
    allocations = [{"kind": "customer_invoice", "invoice_id": invoice, "amount": amount} for invoice, amount in zip(invoices, (1250, 750), strict=True)]
    return {"transaction_id": row, "allocations": allocations, **params}

  async def test_settles_each_invoice_by_its_share(self, world: CommitWorld) -> None:
    params = await self.batch(world)
    await world.done("match_batch_allocate", params)
    statuses = [(await world.row("invoices", allocation["invoice_id"]))["status"] for allocation in params["allocations"]]
    assert statuses == ["paid", "partially_paid"]
    assert (await world.approve("match_batch_allocate", params)).row["status"] == "rejected"

  async def test_vouchers_that_already_add_up_to_the_row_stop_it(self, world: CommitWorld) -> None:
    params = await self.batch(world)
    entries = [await world.voucher(("1930", amount, 0), ("3001", 0, amount), day="2026-06-10") for amount in (1200, 800)]
    before = await world.count("journal_entries")
    approved = await world.approve("match_batch_allocate", params)
    assert approved.refusal == (409, "BATCH_TX_POSSIBLE_DUPLICATE", "rejected")
    stale = await world.approve("match_batch_allocate", {**params, "force": True, "expected_journal_entry_ids": [str(uuid4())]})
    assert (stale.row["status"], await world.count("journal_entries")) == ("rejected", before)
    await world.done("match_batch_allocate", {**params, "force": True, "expected_journal_entry_ids": entries})
    assert await world.count("journal_entries") == before + 1

  async def test_refuses_unbooked_invoices_under_kontantmetoden(self, world: CommitWorld) -> None:
    params = await self.batch(world)
    await world.settings(accounting_method="cash")
    for allocation in params["allocations"]:
      await world.execute("UPDATE invoices SET journal_entry_id = NULL WHERE id = CAST(:id AS uuid)", id=allocation["invoice_id"])
    approved = await world.approve("match_batch_allocate", params)
    assert (approved.row["status"], bool(approved.result["code"])) == ("rejected", True)
