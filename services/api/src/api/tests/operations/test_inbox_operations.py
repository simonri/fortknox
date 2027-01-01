"""The inbox operations run the dashboard's services (port of src/lib/operations/__tests__/inbox-items-delete-title.test.ts; the runs are
Python-only: Accounted tests them through its v1 doors). What each operation says of itself and accepts is pinned to Accounted in
tests/parity/agent/test_parity_agent_api08_part2.py."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent
from api.operations import inbox_items as ops
from api.operations.inbox_matches import INBOX_ITEMS_MATCH_SUPPLIER, INBOX_ITEMS_MATCH_TRANSACTION
from api.public_v1 import service as public_v1
from api.tests.documents.conftest import fake_while_stubbed, insert_doc
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_document, insert_posted_journal_entry, insert_transaction, insert_user, seed_company
from api.tests.operations.door import Door
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

READING = {"documentKind": "supplier_invoice", "supplier": {"name": "Konsult AB"}, "invoice": {"invoiceNumber": "F-1"}, "totals": {"total": 125}}


class TestDeleteTitle:
  def test_titles_the_pending_operation_with_the_supplier_and_the_file_name_from_the_dry_run(self) -> None:
    mcp = ops.INBOX_ITEMS_DELETE.mcp
    assert mcp is not None and mcp.stage is not None
    dry_run = {
      "inbox_item_id": str(uuid4()),
      "inbox_item_deleted": True,
      "document_kept": True,
      "supplier_name": "Synthetic Hosting Inc.",
      "file_name": "synthetic-invoice-42.pdf",
      "amount": 20,
      "currency": "USD",
    }
    assert mcp.stage.pending_type == "delete_inbox_item"
    title = mcp.stage.title({"inbox_item_id": dry_run["inbox_item_id"]}, dry_run)
    assert title == "Ta bort post ur inkorgen: Synthetic Hosting Inc., synthetic-invoice-42.pdf"
    # The approval card reads the preview as the dry run gave it: no would_delete next to a document id.
    assert mcp.stage.preview is None

  @pytest.mark.parametrize(
    ("preview", "title"),
    [
      ({"email_subject": "Ditt kvitto"}, "Ta bort post ur inkorgen: Ditt kvitto"),
      ({"supplier_name": "  ", "file_name": None, "email_subject": None}, "Ta bort post ur inkorgen"),
      ({}, "Ta bort post ur inkorgen"),
    ],
  )
  def test_names_what_the_preview_has(self, preview: dict[str, Any], title: str) -> None:
    assert ops.delete_inbox_item_title(preview) == title

  def test_keeps_the_title_within_200_characters(self) -> None:
    assert len(ops.delete_inbox_item_title({"file_name": "x" * 400})) == 200


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  """The v1 cursor codec while public_api's stubs: these cases read one page."""
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", lambda cursor: None)
  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", lambda row: f"after {row['id']}")


@pytest.fixture(autouse=True)
def looked_up(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The items match on arrival looked up in the bank."""
  calls: list[str] = []

  async def propose(_session: Any, _company_id: Any, inbox_item_id: Any, _log: Any = None) -> None:
    calls.append(str(inbox_item_id))

  monkeypatch.setattr(agent, "propose_bank_match_for_inbox_item", propose)
  return calls


class Inbox(Door):
  async def scalar(self, sql: str, **params: Any) -> Any:
    return (await self.session.execute(text(sql), params)).scalar_one_or_none()

  async def document(self, **columns: Any) -> str:
    return str(await insert_doc(self.session, self, **columns))  # type: ignore[arg-type]

  async def item(self, **columns: Any) -> str:
    if "document_id" not in columns:
      columns["document_id"] = await self.document()
    row = {"company_id": self.company_id, "user_id": self.user_id, "status": "received", "source": "upload", "extracted_data": json.dumps(READING), **columns}
    values = ", ".join("CAST(:extracted_data AS jsonb)" if key == "extracted_data" else f":{key}" for key in row)
    return str(await self.scalar(f"INSERT INTO invoice_inbox_items ({', '.join(row)}) VALUES ({values}) RETURNING id", **row))

  async def exists(self, item_id: str) -> bool:
    return bool(await self.scalar("SELECT count(*) FROM invoice_inbox_items WHERE id = :i", i=item_id))

  async def value(self, item_id: str, column: str) -> Any:
    found = await self.scalar(f"SELECT {column} FROM invoice_inbox_items WHERE id = :i", i=item_id)
    return str(found) if isinstance(found, UUID) else found

  async def supplier(self) -> str:
    sql = "INSERT INTO suppliers (company_id, user_id, name, supplier_type) VALUES (:c, :u, 'Konsult AB', 'swedish_business') RETURNING id"
    return str(await self.scalar(sql, c=self.company_id, u=self.user_id))

  async def transaction(self) -> str:
    return str(await insert_transaction(self.session, self.company_id, self.user_id))

  async def removed(self, **columns: Any) -> tuple[str, str]:
    """A deleted item: gone from the inbox, its row kept by the decision the deletion wrote (agent.api.26 ports that write)."""
    document = await self.document()
    item = await self.item(document_id=document, **columns)
    kept = await self.scalar("SELECT to_jsonb(i) FROM invoice_inbox_items i WHERE id = :i", i=item)
    await self.session.execute(text("DELETE FROM invoice_inbox_items WHERE id = :i"), {"i": item})
    sql = """
      INSERT INTO suggestion_log (company_id, kind, document_id, suggestions, outcome, actor_type, resolved_by, removed_item)
      VALUES (:c, 'inbox_item', :d, '[]', 'dismissed', 'user', :u, CAST(:r AS jsonb))
    """
    await self.session.execute(text(sql), {"c": self.company_id, "d": document, "u": self.user_id, "r": json.dumps(kept)})
    return item, document


@pytest_asyncio.fixture
async def inbox(session: AsyncSession) -> Inbox:
  seeded = await seed_company(session)
  return Inbox(session, seeded.company_id, seeded.user_id)


@pytest.mark.asyncio
class TestReading:
  async def test_the_list_filters_and_pages(self, inbox: Inbox) -> None:
    received, failed = await inbox.item(), await inbox.item(status="error", error_message="Oläslig")

    async def listed(**filters: str) -> set[str]:
      return {item["inbox_item_id"] for item in (await inbox.call(ops.INBOX_ITEMS_LIST, filters)).data["inbox_items"]}

    assert await listed() == {received, failed}
    assert await listed(status="error") == {failed}
    page = (await inbox.call(ops.INBOX_ITEMS_LIST, {"limit": "1"})).data
    assert (len(page["inbox_items"]), page["next_cursor"]) == (1, f"after {page['inbox_items'][0]['inbox_item_id']}")

  async def test_one_item_adds_the_reading_only_when_asked(self, inbox: Inbox) -> None:
    item = await inbox.item()
    plain = (await inbox.call(ops.INBOX_ITEMS_GET, {"inbox_item_id": item})).data
    assert (plain["inbox_item_id"], plain["vendor_name"], plain["extracted_data"]) == (item, "Konsult AB", READING)
    assert "reading" not in plain
    read = (await inbox.call(ops.INBOX_ITEMS_GET, {"inbox_item_id": item, "include": "reading"})).data
    assert read["reading"]["inbox_item_id"] == item
    assert (await inbox.call(ops.INBOX_ITEMS_GET, {"inbox_item_id": str(uuid4())})).code == "INBOX_ITEM_NOT_FOUND"


@pytest.mark.asyncio
class TestRemovalAndRestore:
  async def test_a_delete_removes_the_item_and_keeps_its_document(self, inbox: Inbox) -> None:
    document = await inbox.document()
    item = await inbox.item(document_id=document)
    dry = await inbox.call(ops.INBOX_ITEMS_DELETE, {"inbox_item_id": item}, dry_run=True)
    assert (dry.ok, dry.dry_run, await inbox.exists(item)) == (True, True, True)
    assert dry.preview is not None
    assert "Konsult AB" in ops.delete_inbox_item_title(dry.preview)

    outcome = await inbox.call(ops.INBOX_ITEMS_DELETE, {"inbox_item_id": item})
    assert outcome.data == {"inbox_item_id": item, "deleted": True}
    assert not await inbox.exists(item)
    assert await inbox.scalar("SELECT count(*) FROM document_attachments WHERE id = :d", d=document) == 1

  async def test_a_deleted_item_is_listed_and_put_back_once(self, inbox: Inbox) -> None:
    item, document = await inbox.removed(email_subject="Faktura")
    listed = (await inbox.call(ops.INBOX_ITEMS_LIST_REMOVED, {})).data["removed_items"]
    assert [(row["inbox_item_id"], row["document_id"], row["vendor_name"], row["email_subject"]) for row in listed] == [
      (item, document, "Konsult AB", "Faktura")
    ]
    assert listed[0]["removed_by"] == {"actor_type": "user", "user_id": str(inbox.user_id)}

    dry = await inbox.call(ops.INBOX_ITEMS_RESTORE, {"inbox_item_id": item}, dry_run=True)
    assert (dry.ok, dry.dry_run, await inbox.exists(item)) == (True, True, False)
    restored = await inbox.call(ops.INBOX_ITEMS_RESTORE, {"inbox_item_id": item})
    assert restored.data == {"inbox_item_id": item, "document_id": document, "restored": True}
    assert await inbox.value(item, "extracted_data") == READING
    assert (await inbox.call(ops.INBOX_ITEMS_LIST_REMOVED, {})).data == {"removed_items": []}
    assert not (await inbox.call(ops.INBOX_ITEMS_RESTORE, {"inbox_item_id": item})).ok

  async def test_a_viewer_and_another_company_put_nothing_back(self, inbox: Inbox) -> None:
    item, _ = await inbox.removed()
    viewer = await insert_user(inbox.session)
    await insert_company_member(inbox.session, inbox.company_id, viewer, "viewer")
    refused = await Inbox(inbox.session, inbox.company_id, viewer).call(ops.INBOX_ITEMS_RESTORE, {"inbox_item_id": item})
    assert (refused.ok, refused.code) == (False, "FORBIDDEN")
    other = await seed_company(inbox.session)
    outcome = await Inbox(inbox.session, other.company_id, other.user_id).call(ops.INBOX_ITEMS_RESTORE, {"inbox_item_id": item})
    assert (outcome.ok, await inbox.exists(item)) == (False, False)


@pytest.mark.asyncio
class TestPairing:
  async def test_match_and_unmatch_a_transaction(self, inbox: Inbox, looked_up: list[str]) -> None:
    item, transaction = await inbox.item(document_id=None), await inbox.transaction()
    pair = {"inbox_item_id": item, "transaction_id": transaction}
    assert (await inbox.call(INBOX_ITEMS_MATCH_TRANSACTION, pair, dry_run=True)).dry_run
    assert await inbox.value(item, "matched_transaction_id") is None
    matched = await inbox.call(INBOX_ITEMS_MATCH_TRANSACTION, pair)
    assert matched.data == {"inbox_item_id": item, "matched_transaction_id": transaction}
    assert looked_up == []

    assert (await inbox.call(ops.INBOX_ITEMS_UNMATCH_TRANSACTION, {"inbox_item_id": item}, dry_run=True)).dry_run
    assert (await inbox.value(item, "matched_transaction_id"), looked_up) == (transaction, [])
    released = await inbox.call(ops.INBOX_ITEMS_UNMATCH_TRANSACTION, {"inbox_item_id": item})
    assert released.data == {"inbox_item_id": item, "matched_transaction_id": None, "released_transaction_id": transaction}
    assert (await inbox.value(item, "matched_transaction_id"), looked_up) == (None, [item])

  async def test_a_document_that_does_not_fit_the_row_needs_a_reason(self, inbox: Inbox) -> None:
    item, transaction = await inbox.item(), await inbox.transaction()
    pair = {"inbox_item_id": item, "transaction_id": transaction}
    refused = await inbox.call(INBOX_ITEMS_MATCH_TRANSACTION, pair)
    assert (refused.ok, refused.code) == (False, "DOC_ROW_MISMATCH")
    assert await inbox.value(item, "matched_transaction_id") is None
    assert (await inbox.call(INBOX_ITEMS_MATCH_TRANSACTION, {**pair, "mismatch_reason": "right_document"})).ok

  async def test_match_a_supplier_then_looks_in_the_bank(self, inbox: Inbox, looked_up: list[str]) -> None:
    item, supplier = await inbox.item(), await inbox.supplier()
    pair = {"inbox_item_id": item, "supplier_id": supplier}
    assert (await inbox.call(INBOX_ITEMS_MATCH_SUPPLIER, pair, dry_run=True)).dry_run
    assert looked_up == []
    assert (await inbox.call(INBOX_ITEMS_MATCH_SUPPLIER, pair)).data == {"inbox_item_id": item, "matched_supplier_id": supplier}
    assert (await inbox.value(item, "matched_supplier_id"), looked_up) == (supplier, [item])
    assert not (await inbox.call(INBOX_ITEMS_MATCH_SUPPLIER, {**pair, "supplier_id": str(uuid4())})).ok
    assert looked_up == [item]


@pytest.mark.asyncio
class TestCorrectAndConvert:
  async def test_a_correction_writes_only_the_sent_fields_and_looks_in_the_bank(self, inbox: Inbox, looked_up: list[str]) -> None:
    item = await inbox.item()
    body = {"inbox_item_id": item, "supplier": {"name": "Rätt AB"}}
    assert (await inbox.call(ops.INBOX_ITEMS_UPDATE_EXTRACTED_DATA, body, dry_run=True)).dry_run
    assert (await inbox.value(item, "extracted_data"), looked_up) == (READING, [])
    corrected = (await inbox.call(ops.INBOX_ITEMS_UPDATE_EXTRACTED_DATA, body)).data
    stored = await inbox.value(item, "extracted_data")
    assert corrected == {"inbox_item_id": item, "extracted_data": stored}
    assert (stored["supplier"]["name"], stored["invoice"]["invoiceNumber"], looked_up) == ("Rätt AB", "F-1", [item])

  async def test_the_conversion_registers_the_invoice_from_the_item(self, inbox: Inbox) -> None:
    item = await inbox.item()
    await inbox.session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, accounting_method, defer_invoice_booking) VALUES (:c, :u, 'accrual', true)
        ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'accrual', defer_invoice_booking = true
      """),
      {"c": inbox.company_id, "u": inbox.user_id},
    )
    body = {
      "inbox_item_id": item,
      "supplier_id": await inbox.supplier(),
      "supplier_invoice_number": "F-1",
      "invoice_date": "2026-05-02",
      "due_date": "2026-06-01",
      "items": [{"description": "Konsulttjänster", "amount": 100.1, "account_number": "6550", "vat_rate": 0.25}],
    }
    count = "SELECT count(*) FROM supplier_invoices WHERE company_id = :c"
    assert (await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, body, dry_run=True)).dry_run
    assert await inbox.scalar(count, c=inbox.company_id) == 0

    outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, body)
    assert (outcome.ok, outcome.created) == (True, True), outcome
    assert await inbox.value(item, "created_supplier_invoice_id") == outcome.data["supplier_invoice_id"]
    assert (outcome.data["inbox_item_id"], outcome.data["registration_journal_entry_id"]) == (item, None)
    again = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, body)
    assert (again.ok, await inbox.scalar(count, c=inbox.company_id)) == (False, 1)

  @pytest_asyncio.fixture
  async def convertible(self, inbox: Inbox) -> dict[str, Any]:
    """A VAT-registered company that books on issue, and an item to convert."""
    await inbox.session.execute(
      text("INSERT INTO company_settings (company_id, user_id, accounting_method, vat_registered) VALUES (:c, :u, 'accrual', true)"),
      {"c": inbox.company_id, "u": inbox.user_id},
    )
    return {
      "inbox_item_id": await inbox.item(),
      "supplier_id": await inbox.supplier(),
      "supplier_invoice_number": "F-1",
      "invoice_date": "2026-05-02",
      "due_date": "2026-06-01",
      "items": [{"description": "Leasingbil", "amount": 1000, "account_number": "5615", "vat_rate": 0.25}],
    }

  async def test_the_conversion_keeps_the_vat_a_line_states(self, inbox: Inbox, convertible: dict[str, Any]) -> None:
    line = {**convertible["items"][0], "vat_amount": 125}
    outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, {**convertible, "items": [line]}, dry_run=True)
    assert outcome.preview is not None
    assert (outcome.preview["vat_amount"], outcome.preview["total"]) == (125, 1125)

  async def test_the_conversion_takes_a_vat_breakdown_that_fits_the_lines_and_refuses_one_that_does_not(
    self, inbox: Inbox, convertible: dict[str, Any]
  ) -> None:
    fits = {**convertible, "vat_breakdown": [{"vat_rate": 0.25, "vat_amount": 250.01}]}
    outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, fits, dry_run=True)
    assert outcome.preview is not None
    assert (float(outcome.preview["vat_amount"]), outcome.preview["vat_by_rate"][0]["source"]) == (250.01, "stated")
    off = {**convertible, "vat_breakdown": [{"vat_rate": 0.25, "vat_amount": 999}]}
    refused = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, off, dry_run=True)
    assert (refused.ok, refused.code) == (False, "VAT_BREAKDOWN_MISMATCH")

  async def test_the_conversion_stores_whether_an_eu_purchase_is_goods_or_services(self, inbox: Inbox, convertible: dict[str, Any]) -> None:
    await inbox.session.execute(text("UPDATE suppliers SET supplier_type = 'eu_business' WHERE company_id = :c"), {"c": inbox.company_id})
    await inbox.session.execute(text("UPDATE company_settings SET defer_invoice_booking = true WHERE company_id = :c"), {"c": inbox.company_id})
    line = {"description": "Varor", "amount": 1000, "account_number": "4010"}
    body = {**convertible, "items": [line], "reverse_charge_kind": "eu_goods"}
    outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, body)
    assert outcome.ok, outcome
    assert await inbox.scalar("SELECT reverse_charge_kind FROM supplier_invoices WHERE company_id = :c", c=inbox.company_id) == "eu_goods"

  async def test_the_conversion_refuses_an_item_a_live_verifikat_books(self, inbox: Inbox, convertible: dict[str, Any]) -> None:
    period = await inbox.scalar("SELECT id FROM fiscal_periods WHERE company_id = :c", c=inbox.company_id)
    entry = await insert_posted_journal_entry(inbox.session, Seeded(inbox.user_id, inbox.company_id, period), voucher_number=1)
    await inbox.session.execute(text("UPDATE invoice_inbox_items SET created_journal_entry_id = :e WHERE company_id = :c"), {"e": entry, "c": inbox.company_id})
    for dry_run in (True, False):
      outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, convertible, dry_run=dry_run)
      assert (outcome.ok, outcome.code) == (False, "INBOX_ITEM_ALREADY_BOOKED")
      assert outcome.details is not None and outcome.details["journal_entry_id"] == str(entry)
    assert await inbox.scalar("SELECT count(*) FROM supplier_invoices WHERE company_id = :c", c=inbox.company_id) == 0

  async def test_the_conversion_refuses_an_item_whose_pair_a_live_verifikat_books(self, inbox: Inbox, convertible: dict[str, Any]) -> None:
    """One vendor mail, its invoice and its receipt: the receipt is booked, so the invoice would book the purchase twice."""
    reading = {
      "documentKind": "supplier_invoice",
      "supplier": {"name": "Anthropic, PBC"},
      "invoice": {"invoiceNumber": "ANTH-1", "invoiceDate": "2026-05-02", "dueDate": "2026-05-02", "currency": "SEK"},
      "totals": {"total": 1250},
    }
    period = await inbox.scalar("SELECT id FROM fiscal_periods WHERE company_id = :c", c=inbox.company_id)
    seeded = Seeded(inbox.user_id, inbox.company_id, period)
    entry = await insert_posted_journal_entry(inbox.session, seeded, voucher_number=1)
    receipt = await inbox.item()
    for item, document_kind in ((convertible["inbox_item_id"], "supplier_invoice"), (receipt, "receipt")):
      await inbox.session.execute(
        text("""UPDATE invoice_inbox_items SET source = 'email', resend_email_id = 'mail-1', document_id = :d,
                extracted_data = CAST(:x AS jsonb), created_journal_entry_id = :e WHERE id = CAST(:i AS uuid)"""),
        {
          "i": item,
          "d": await insert_document(inbox.session, seeded, None),
          "x": json.dumps({**reading, "documentKind": document_kind}),
          "e": entry if item == receipt else None,
        },
      )
    for dry_run in (True, False):
      outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, convertible, dry_run=dry_run)
      assert (outcome.ok, outcome.code) == (False, "INBOX_ITEM_PAIR_ALREADY_BOOKED")
    assert await inbox.scalar("SELECT count(*) FROM supplier_invoices WHERE company_id = :c", c=inbox.company_id) == 0

  async def test_the_conversion_runs_the_invoices_own_cross_field_rules(self, inbox: Inbox) -> None:
    line = {"description": "Licens", "amount": 100, "account_number": "6540", "vat_rate": 0, "accrual_period_start": "2026-05-01"}
    body = {
      "inbox_item_id": await inbox.item(),
      "supplier_id": await inbox.supplier(),
      "supplier_invoice_number": "F-1",
      "invoice_date": "2026-05-02",
      "due_date": "2026-06-01",
      "items": [line],
    }
    outcome = await inbox.call(ops.INBOX_ITEMS_CONVERT_TO_SUPPLIER_INVOICE, body)
    assert (outcome.ok, outcome.code) == (False, "VALIDATION_ERROR")
    assert isinstance(outcome.details, dict)
    assert all(issue["field"].startswith("items.0.") and issue["message"] for issue in outcome.details["issues"]), outcome.details
