"""Approved customer and supplier invoice work, against real tables and the real engine. Ports of src/lib/pending-operations/__tests__/
{create-invoice-executor,staged-fx-rates,staged-fx-batch,delete-draft-invoice-executor,credit-invoice-executor,mark-invoice-paid,
mark-invoice-paid-sale-first,link-invoice-voucher-share,link-supplier-invoice-voucher,register-booked-invoice-executor,
register-booked-supplier-invoice-executor,approve-supplier-invoice-bulk-notify,match-transaction-invoice-*}.test.ts and the invoice parts of
commit-duplicate-guard and executors.test.ts. What the services behind an executor refuse is tested with them; here it is what the approval
passes them, what it answers and how the operation is left."""

from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.agent.pending.commit import invoices
from api.bookkeeping.service import AccountsNotInChartError
from api.currency import riksbanken
from api.invoices.credit_invoice import CreditInvoiceResult
from api.invoices.duplicate_guard_history import GUARD_BYPASSED_ACTION
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls, scalars
from api.tests.fixtures.pg import insert_cash_account, insert_fiscal_period

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
SALES_ACCOUNTS = ("1510", "1930", "2611", "2440", "2641", "3001", "3740", "5410", "6570", "2420")


@pytest_asyncio.fixture(autouse=True)
async def chart(world: CommitWorld) -> None:
  """The accounts of a sale, and a fiscal year for what is dated today (a credit note)."""
  await world.chart(*SALES_ACCOUNTS)
  year = date.today().year
  if year != 2026:
    days = {"period_start": date(year, 1, 1), "period_end": date(year, 12, 31)}
    await insert_fiscal_period(world.session, world.tenant.user_id, world.company, name=str(year), **days)


class Riksbank:
  """What Riksbanken answers, and how often it was asked."""

  def __init__(self) -> None:
    self.status, self.observations, self.urls = 200, [{"date": "2026-05-04", "value": 11.5}], list[str]()

  async def fetch(self, url: str) -> httpx.Response:
    self.urls.append(url)
    return httpx.Response(self.status, json=self.observations, headers={"Retry-After": "30"} if self.status == 429 else {})


@pytest.fixture
def riksbank(monkeypatch: pytest.MonkeyPatch) -> Riksbank:
  bank = Riksbank()
  monkeypatch.setattr(riksbanken, "_riksbanken_fetch", bank.fetch)
  return bank


LINE = {"description": "Konsult", "quantity": 2, "unit": "tim", "unit_price": 500, "vat_rate": 25}


class TestCreateInvoice:
  async def staged(self, world: CommitWorld, *items: dict[str, Any], **params: Any) -> dict[str, Any]:
    customer = params.pop("customer_id", None) or await world.customer()
    dates = {"invoice_date": "2026-05-04", "due_date": "2026-06-03"}
    return {"customer_id": customer, **dates, "currency": "SEK", "items": list(items or [LINE]), **params}

  async def create(self, world: CommitWorld, *items: dict[str, Any], **params: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = await world.done("create_invoice", await self.staged(world, *items, **params))
    sql = "SELECT row_to_json(i) FROM invoice_items i WHERE invoice_id = CAST(:id AS uuid) ORDER BY sort_order"
    return await world.row("invoices", data["invoice_id"]), await scalars(world.session, sql, id=str(data["invoice_id"]))

  async def test_keeps_the_staged_rate_and_mirrors_the_total_in_kronor(self, world: CommitWorld) -> None:
    invoice, (item,) = await self.create(world)
    assert float(invoice["paid_amount"]) == 0
    assert (invoice["status"], invoice["invoice_number"], float(invoice["total"]), float(invoice["total_sek"])) == ("draft", None, 1250, 1250)
    assert (float(item["vat_rate"]), invoice["qr_mode"], invoice["default_dimensions"], item["dimensions"]) == (25, None, {}, {})

  async def test_a_company_without_moms_bills_none(self, world: CommitWorld) -> None:
    await world.settings(vat_registered=False)
    invoice, (item,) = await self.create(world)
    assert (float(invoice["vat_amount"]), float(invoice["total"]), float(item["vat_rate"])) == (0, 1000, 0)

  async def test_writes_the_staged_qr_mode_and_bags_but_no_invalid_bag(self, world: CommitWorld) -> None:
    await world.settings(dimensions_enabled=True)
    for code in ("P1", "P2"):
      await world.done("create_dimension_value", {"sie_dim_no": 6, "code": code, "name": code})
    invoice, (item,) = await self.create(world, {**LINE, "dimensions": {"6": "P2"}}, qr_mode="swish", default_dimensions={"6": "P1"})
    assert (invoice["qr_mode"], invoice["default_dimensions"], item["dimensions"]["6"]) == ("swish", {"6": "P1"}, "P2")
    invoice, _ = await self.create(world, qr_mode="nonsens", default_dimensions={"x": 1})
    assert (invoice["qr_mode"], invoice["default_dimensions"]) == (None, {})

  async def test_text_rows_count_in_no_total(self, world: CommitWorld) -> None:
    text_row = {"line_type": "text", "description": "Enligt avtal", "quantity": 0, "unit": "", "unit_price": 0}
    invoice, items = await self.create(world, text_row, LINE)
    assert (float(invoice["total"]), [item["line_type"] for item in items]) == (1250, ["text", "product"])

  async def test_foreign_business_rates(self, world: CommitWorld) -> None:
    buyer = {"customer_type": "eu_business", "country": "DE", "vat_number": "DE123456789", "vat_number_validated": True}
    customer = await world.customer(**buyer)
    _, (item,) = await self.create(world, {**LINE, "vat_rate": 12}, customer_id=customer)
    assert float(item["vat_rate"]) == 12
    without = {name: value for name, value in LINE.items() if name != "vat_rate"}
    _, (item,) = await self.create(world, without, customer_id=customer)
    assert float(item["vat_rate"]) == 0
    approved = await world.approve("create_invoice", await self.staged(world, {**LINE, "vat_rate": 13}, customer_id=customer))
    assert (approved.result["http_status"], approved.row["status"]) == (400, "rejected")

  async def test_only_the_companys_own_article(self, world: CommitWorld) -> None:
    article = str((await world.done("create_article", {"name": "Konsulttid", "unit": "tim", "price_excl_vat": 500, "vat_rate": 25}))["article_id"])
    _, (item,) = await self.create(world, {**LINE, "article_id": article})
    assert item["article_id"] == article
    approved = await world.approve("create_invoice", await self.staged(world, {**LINE, "article_id": MISSING}))
    assert (approved.row["status"], await world.count("invoices")) == ("rejected", 1)

  async def test_a_quote_is_numbered_in_its_own_series(self, world: CommitWorld) -> None:
    quote, _ = await self.create(world, document_type="quote", valid_until="2026-06-04")
    assert (quote["invoice_number"][:3], quote["quote_status"], quote["document_type"]) == ("OF-", "open", "quote")
    approved = await world.approve("create_invoice", await self.staged(world, document_type="quote"))
    assert (approved.result["http_status"], approved.row["status"]) == (400, "rejected")

  async def test_a_quote_without_a_number_is_not_inserted(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(invoices, "generate_quote_number", Calls(RuntimeError("låst")))
    approved = await world.approve("create_invoice", await self.staged(world, document_type="quote", valid_until="2026-06-04"))
    assert approved.refusal == (500, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED", "rejected")
    assert await world.count("invoices") == 0

  async def test_refuses_a_balance_sheet_account_on_a_taxed_line_and_a_gone_customer(self, world: CommitWorld) -> None:
    await world.chart("1660")
    approved = await world.approve("create_invoice", await self.staged(world, {**LINE, "revenue_account": "1660"}))
    assert (approved.result["http_status"], approved.row["status"]) == (400, "rejected")
    assert (await world.approve("create_invoice", await self.staged(world, customer_id=MISSING))).refusal == (404, None, "rejected")
    assert await world.count("invoices") == 0

  async def test_a_foreign_invoice_takes_the_rate_of_its_own_date(self, world: CommitWorld, riksbank: Riksbank) -> None:
    invoice, _ = await self.create(world, currency="EUR")
    assert (float(invoice["exchange_rate"]), str(invoice["exchange_rate_date"]), float(invoice["total_sek"])) == (11.5, "2026-05-04", 14375)
    await self.create(world, currency="EUR")
    assert len(riksbank.urls) == 1

  async def test_refuses_without_a_rate_and_waits_for_one_that_will_come(self, world: CommitWorld, riksbank: Riksbank) -> None:
    riksbank.observations = []
    approved = await world.approve("create_invoice", await self.staged(world, currency="EUR"))
    assert (approved.result["http_status"], approved.row["status"]) == (400, "rejected")
    riksbank.status = 429
    approved = await world.approve("create_invoice", await self.staged(world, currency="USD"))
    assert (approved.result["http_status"], approved.row["status"], await world.count("invoices")) == (503, "pending", 0)


class TestUpdateInvoice:
  async def draft(self, world: CommitWorld) -> str:
    staged = {"customer_id": await world.customer(), "invoice_date": "2026-05-04", "due_date": "2026-06-03", "currency": "SEK", "items": [LINE]}
    return str((await world.done("create_invoice", staged))["invoice_id"])

  async def test_rewrites_the_header_and_then_the_lines(self, world: CommitWorld) -> None:
    invoice = await self.draft(world)
    data = await world.done("update_invoice", {"invoice_id": invoice, "changes": {"your_reference": "Anna"}})
    assert (data["items_replaced"], data["item_count"], float(data["total"])) == (False, 1, 1250)
    items = [LINE, {**LINE, "description": "Resa", "quantity": 1, "unit_price": 100}]
    data = await world.done("update_invoice", {"invoice_id": invoice, "changes": {"items": items}})
    assert (data["items_replaced"], data["item_count"], float(data["total"])) == (True, 2, 1375)
    row = await world.row("invoices", invoice)
    assert (row["your_reference"], float(row["total"]), str(row["due_date"])) == ("Anna", 1375, "2026-06-03")

  async def test_refuses_an_issued_invoice_an_unknown_one_and_a_foreign_article(self, world: CommitWorld) -> None:
    change = {"changes": {"notes": "x"}}
    assert (await world.approve("update_invoice", {"invoice_id": await world.invoice(), **change})).refusal == (409, None, "rejected")
    assert (await world.approve("update_invoice", {"invoice_id": MISSING, **change})).refusal == (404, None, "rejected")
    assert (await world.approve("update_invoice", {"invoice_id": "nej", **change})).refusal == (400, None, "rejected")
    foreign = {"items": [{**LINE, "article_id": MISSING}]}
    approved = await world.approve("update_invoice", {"invoice_id": await self.draft(world), "changes": foreign})
    assert (approved.refusal, approved.result["error"]) == ((400, None, "rejected"), f"Artikel {MISSING} finns inte i företaget")


class TestDeleteDraft:
  async def test_deletes_an_unnumbered_draft_and_makulerar_a_numbered_one(self, world: CommitWorld) -> None:
    draft = await world.invoice(status="draft", invoice_number=None)
    assert await world.done("delete_draft_invoice", {"invoice_id": draft, "expected_invoice_number": None}) == {"invoice_id": draft, "deleted": True}
    assert await world.count("invoices") == 0
    numbered = await world.invoice(status="draft", invoice_number="F-7")
    data = await world.done("delete_draft_invoice", {"invoice_id": numbered, "expected_invoice_number": "F-7"})
    assert (data["cancelled"], data["invoice_number"]) == (True, "F-7")
    row = await world.row("invoices", numbered)
    assert (row["status"], row["invoice_number"]) == ("cancelled", "F-7")

  async def test_a_draft_numbered_or_issued_since_staging_is_refused(self, world: CommitWorld) -> None:
    numbered = await world.invoice(status="draft", invoice_number="F-7")
    approved = await world.approve("delete_draft_invoice", {"invoice_id": numbered, "expected_invoice_number": None})
    assert approved.refusal == (409, "INVOICE_CANCEL_RACE", "rejected")
    assert (await world.row("invoices", numbered))["status"] == "draft"
    sent = await world.invoice(invoice_number="F-8")
    assert (await world.approve("delete_draft_invoice", {"invoice_id": sent})).refusal == (409, "INVOICE_DELETE_NOT_DRAFT", "rejected")
    assert (await world.approve("delete_draft_invoice", {"invoice_id": MISSING})).refusal == (404, "INVOICE_NOT_FOUND", "rejected")
    assert (await world.approve("delete_draft_invoice", {})).refusal == (400, None, "rejected")


class TestCreditInvoice:
  async def booked(self, world: CommitWorld) -> str:
    entry = await world.voucher(("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    return await world.invoice(journal_entry_id=entry, invoice_date=date(2026, 5, 4), due_date=date(2026, 6, 3), remaining_amount=1250)

  async def test_credits_an_invoice_staged_in_the_old_shape_once(self, world: CommitWorld) -> None:
    invoice = await self.booked(world)
    data = await world.done("credit_invoice", {"invoice_id": invoice, "reason": "Fel pris"})
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1250, "2611": 250, "3001": 1000}
    assert (bool(data["warning"]), "original_journal_entry_id" in data) == (True, False)
    assert (await world.row("invoices", invoice))["status"] == "credited"
    credit_note = await world.row("invoices", data["credit_note_id"])
    assert str(credit_note["credited_invoice_id"]) == invoice
    approved = await world.approve("credit_invoice", {"invoice_id": invoice})
    assert approved.refusal == (409, "INVOICE_CREDIT_ALREADY_CREDITED", "rejected")

  async def test_a_refused_verifikat_leaves_the_original(self, world: CommitWorld) -> None:
    invoice = await self.booked(world)
    await world.execute("UPDATE fiscal_periods SET locked_at = now() WHERE company_id = :c", c=world.company)
    assert (await world.approve("credit_invoice", {"invoice_id": invoice})).refusal == (400, "INVOICE_CREDIT_PERIOD_LOCKED", "rejected")
    assert ((await world.row("invoices", invoice))["status"], await world.count("invoices", "credited_invoice_id IS NOT NULL")) == ("sent", 0)

  @pytest.mark.parametrize("posted", [{"journal_entry_id": "je-credit"}, {"original_journal_entry_id": "je-original"}])
  async def test_what_posted_before_a_later_failure_is_named(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, posted: dict[str, str]) -> None:
    result = CreditInvoiceResult(ok=False, code="INVOICE_CREDIT_JOURNAL_ENTRY_FAILED", posted_ids=posted)
    monkeypatch.setattr(invoices, "credit_invoice", Calls(result))
    approved = await world.approve("credit_invoice", {"invoice_id": MISSING})
    assert (approved.row["status"], approved.row["result_data"]["posted_ids"]) == ("failed_partial", posted)

  async def test_refuses_without_an_invoice_or_an_unknown_one(self, world: CommitWorld) -> None:
    assert (await world.approve("credit_invoice", {})).refusal == (400, None, "rejected")
    assert (await world.approve("credit_invoice", {"invoice_id": MISSING})).refusal == (404, "INVOICE_CREDIT_ORIGINAL_NOT_FOUND", "rejected")


class TestConvertInvoice:
  async def quote(self, world: CommitWorld, number: str = "OF-1") -> str:
    return await world.invoice(document_type="quote", invoice_number=number, quote_status="open", status="draft")

  async def test_a_quote_becomes_an_invoice_or_an_order(self, world: CommitWorld) -> None:
    data = await world.done("convert_invoice", {"invoice_id": await self.quote(world)})
    row = await world.row("invoices", data["invoice_id"])
    assert (row["document_type"], row["status"], float(row["total"])) == ("invoice", "draft", 1250)
    data = await world.done("convert_invoice", {"invoice_id": await self.quote(world, "OF-2"), "target": "order"})
    assert (await world.row("sales_orders", data["sales_order_id"]))["order_number"] == data["order_number"]

  async def test_bills_a_part_and_refuses_an_impossible_one(self, world: CommitWorld) -> None:
    quote = await self.quote(world)
    data = await world.done("convert_invoice", {"invoice_id": quote, "percent": 50})
    assert float((await world.row("invoices", data["invoice_id"]))["total"]) == 625
    for part in ({"percent": 101}, {"percent": 10, "amount": 100}):
      assert (await world.approve("convert_invoice", {"invoice_id": quote, **part})).refusal == (400, "VALIDATION_ERROR", "rejected")
    assert (await world.approve("convert_invoice", {"invoice_id": MISSING})).row["status"] == "rejected"


class TestMarkInvoicePaid:
  async def booked(self, world: CommitWorld, **columns: Any) -> str:
    entry = await world.voucher(("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    return await world.invoice(journal_entry_id=entry, **{"remaining_amount": 1250, **columns})

  async def test_settles_the_whole_remaining_amount(self, world: CommitWorld) -> None:
    invoice = await self.booked(world)
    data = await world.done("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    assert (data["status"], float(data["remaining_amount"]), "sale_journal_entry_id" in data) == ("paid", 0, False)
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1250, "1930": 1250}
    assert (await world.row("invoices", invoice))["status"] == "paid"

  async def test_completes_a_partly_paid_invoice(self, world: CommitWorld) -> None:
    invoice = await self.booked(world, status="partially_paid", paid_amount=250, remaining_amount=1000)
    data = await world.done("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1000, "1930": 1000}

  async def test_books_on_the_staged_account_while_it_is_the_companys(self, world: CommitWorld) -> None:
    await world.chart("1940")
    await insert_cash_account(world.session, world.company, "1940")
    paid = {"payment_date": "2026-06-10", "payment_account": "1940"}
    data = await world.done("mark_invoice_paid", {"invoice_id": await self.booked(world), **paid})
    assert (await world.lines(data["journal_entry_id"]))["1940"] == 1250
    approved = await world.approve("mark_invoice_paid", {"invoice_id": await self.booked(world, invoice_number="F-2"), **paid, "payment_account": "1950"})
    assert approved.refusal == (409, "INVOICE_PAID_PAYMENT_ACCOUNT_INVALID", "rejected")
    assert "Möjliga konton: 1940." in approved.result["error"]

  @pytest.mark.parametrize("document_type", ["quote", "delivery_note"])
  async def test_refuses_what_is_no_claim(self, world: CommitWorld, document_type: str) -> None:
    invoice = await world.invoice(document_type=document_type)
    approved = await world.approve("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    assert (approved.result["http_status"], approved.row["status"], await world.count("journal_entries")) == (409, "rejected", 0)

  async def test_refuses_a_credit_draft_a_future_date_and_an_unknown_invoice(self, world: CommitWorld) -> None:
    invoice = await self.booked(world)
    future = await world.approve("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2099-01-01"})
    assert (future.result["http_status"], future.row["status"]) == (409, "rejected")
    await world.invoice(status="draft", invoice_number=None, credited_invoice_id=invoice)
    drafted = await world.approve("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    assert (drafted.result["http_status"], drafted.row["status"]) == (409, "rejected")
    assert (await world.approve("mark_invoice_paid", {"invoice_id": MISSING})).refusal == (404, None, "rejected")

  async def test_an_unreadable_method_hands_the_operation_back(self, world: CommitWorld) -> None:
    invoice = await self.booked(world)
    await world.execute("ALTER TABLE company_settings RENAME COLUMN accounting_method TO accounting_method_gone")
    approved = await world.approve("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    assert (approved.result["http_status"], approved.row["status"]) == (503, "pending")

  async def test_an_unlinked_bank_row_that_looks_like_the_payment_stops_it(self, world: CommitWorld) -> None:
    invoice = await self.booked(world, invoice_number="F-77", customer_id=await world.customer(name="Byggbolaget AB"))
    await world.transaction(1250, date(2026, 6, 9), description="Byggbolaget AB F-77", is_business=True)
    params = {"invoice_id": invoice, "payment_date": "2026-06-10"}
    approved = await world.approve("mark_invoice_paid", params)
    assert (approved.result["http_status"], approved.row["status"]) == (409, "rejected")
    assert "faktura F-77" in approved.result["error"]
    data = await world.done("mark_invoice_paid", {**params, "allow_duplicate": True})
    sql = "SELECT new_state ->> 'journal_entry_id' FROM audit_log WHERE company_id = :c AND action = :action"
    assert await scalars(world.session, sql, c=world.company, action=GUARD_BYPASSED_ACTION) == [str(data["journal_entry_id"])]

  async def test_a_deferred_sale_is_booked_first_and_named(self, world: CommitWorld) -> None:
    await world.settings(defer_invoice_booking=True)
    invoice = await world.invoice(remaining_amount=1250, invoice_date=date(2026, 5, 4), due_date=date(2026, 6, 3))
    data = await world.done("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    assert await world.lines(data["sale_journal_entry_id"]) == {"1510": 1250, "2611": -250, "3001": -1000}
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1250, "1930": 1250}

  async def test_a_missing_account_of_the_sale_reaches_the_dispatcher(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = {"ok": False, "code": "BOOKKEEPING_ERROR", "error": AccountsNotInChartError(["3001"])}
    monkeypatch.setattr(invoices, "settle_invoice_payment", Calls(refusal))
    approved = await world.approve("mark_invoice_paid", {"invoice_id": await self.booked(world), "payment_date": "2026-06-10"})
    assert (approved.result["code"], approved.row["status"]) == ("ACCOUNTS_NOT_IN_CHART", "pending")

  @pytest.mark.parametrize(
    ("refusal", "status", "left"),
    [
      ({"code": "INVOICE_PAID_RACE"}, 409, "rejected"),
      ({"code": "UPDATE_FAILED"}, 500, "rejected"),
      ({"code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": "payment_row_insert_failed"}}, 500, "rejected"),
      ({"code": "INVOICE_PAID_BOOK_FAILED", "details": {"reason": "no_journal_entry_created"}}, 422, "rejected"),
    ],
  )
  async def test_what_the_settlement_refuses(
    self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, refusal: dict[str, Any], status: int, left: str
  ) -> None:
    monkeypatch.setattr(invoices, "settle_invoice_payment", Calls({"ok": False, **refusal}))
    approved = await world.approve("mark_invoice_paid", {"invoice_id": await self.booked(world), "payment_date": "2026-06-10"})
    assert (approved.result["http_status"], approved.row["status"]) == (status, left)

  async def test_the_refund_of_a_credit_note_is_paid_out(self, world: CommitWorld) -> None:
    invoice = await self.booked(world)
    await world.done("mark_invoice_paid", {"invoice_id": invoice, "payment_date": "2026-06-10"})
    credit = await world.done("credit_invoice", {"invoice_id": invoice})
    await world.execute("UPDATE invoices SET status = 'sent' WHERE id = :id AND status = 'draft'", id=credit["credit_note_id"])
    data = await world.done("mark_invoice_paid", {"invoice_id": str(credit["credit_note_id"]), "payment_date": date.today().isoformat()})
    assert (data["refund"], float(data["refunded_amount"]), float(data["owed_after"])) == (True, 1250, 0)
    assert await world.lines(data["journal_entry_id"]) == {"1510": 1250, "1930": -1250}


class TestMatchTransactionInvoice:
  async def open_pair(self, world: CommitWorld, received: Any = 1250, number: str = "F-9") -> dict[str, Any]:
    entry = await world.voucher(("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    invoice = await world.invoice(journal_entry_id=entry, remaining_amount=1250, invoice_number=number)
    return {"transaction_id": await world.transaction(received, date(2026, 6, 10), description="Inbetalning"), "invoice_id": invoice}

  async def test_clears_the_receivable_on_the_rows_own_account(self, world: CommitWorld) -> None:
    await world.chart("1940")
    account = await insert_cash_account(world.session, world.company, "1940")
    params = await self.open_pair(world)
    await world.execute("UPDATE transactions SET cash_account_id = :a WHERE id = :id", a=account, id=params["transaction_id"])
    data = await world.done("match_transaction_invoice", params)
    assert (data["invoice_status"], float(data["paid_amount"])) == ("paid", 1250)
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1250, "1940": 1250}

  async def test_a_part_payment_leaves_the_rest_open(self, world: CommitWorld) -> None:
    params = await self.open_pair(world, 500)
    data = await world.done("match_transaction_invoice", params)
    assert (data["invoice_status"], float((await world.row("invoices", params["invoice_id"]))["remaining_amount"])) == ("partially_paid", 750)

  async def test_an_excess_goes_where_it_was_staged_and_only_with_the_staged_amount(self, world: CommitWorld) -> None:
    params = await self.open_pair(world, 1300)
    assert (await world.approve("match_transaction_invoice", params)).row["status"] == "rejected"
    other = await world.approve("match_transaction_invoice", {**params, "overpayment_account": "2420", "overpayment_amount": 40})
    assert (other.row["status"], await world.count("journal_entries")) == ("rejected", 1)
    data = await world.done("match_transaction_invoice", {**params, "overpayment_account": "2420", "overpayment_amount": 50})
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1250, "1930": 1300, "2420": -50}
    assert data["overpayment"]

  async def test_a_providers_fee_is_booked_only_as_staged(self, world: CommitWorld) -> None:
    params = await self.open_pair(world, 1230)
    other = await world.approve("match_transaction_invoice", {**params, "fee_account": "6570", "fee_amount": 10})
    assert other.row["status"] == "rejected"
    data = await world.done("match_transaction_invoice", {**params, "fee_account": "6570", "fee_amount": 20})
    assert await world.lines(data["journal_entry_id"]) == {"1510": -1250, "1930": 1230, "6570": 20}
    assert (data["invoice_status"], bool(data["fee"])) == ("paid", True)

  async def test_a_manual_verifikat_of_the_receipt_stops_it_unless_named(self, world: CommitWorld) -> None:
    params = await self.open_pair(world)
    booked = await world.voucher(("1930", 1250, 0), ("3001", 0, 1250), day="2026-06-10")
    approved = await world.approve("match_transaction_invoice", params)
    assert (approved.result["http_status"], approved.row["status"], "(verifikat " in approved.result["error"]) == (409, "rejected", True)
    stale = await world.approve("match_transaction_invoice", {**params, "force": True, "expected_journal_entry_id": MISSING})
    assert (stale.result["code"], stale.row["status"]) == ("MATCH_INVOICE_FORCE_CANDIDATE_MISMATCH", "rejected")
    data = await world.done("match_transaction_invoice", {**params, "force": True, "expected_journal_entry_id": booked})
    assert data["invoice_status"] == "paid"

  async def test_refuses_a_linked_row_a_credit_note_and_a_locked_date(self, world: CommitWorld) -> None:
    params = await self.open_pair(world)
    await world.done("match_transaction_invoice", params)
    assert (await world.approve("match_transaction_invoice", params)).refusal[0::2] == (409, "rejected")
    row = await world.transaction(1250, date(2026, 6, 11))
    credit = await world.invoice(-1250, credited_invoice_id=params["invoice_id"], invoice_number="K-1", remaining_amount=-1250)
    approved = await world.approve("match_transaction_invoice", {"transaction_id": row, "invoice_id": credit})
    assert approved.refusal == (409, "MATCH_INVOICE_CREDIT_NOTE", "rejected")
    locked = await self.open_pair(world, number="F-10")
    await world.lock()
    approved = await world.approve("match_transaction_invoice", locked)
    assert (approved.result["status"], (await world.row("invoices", locked["invoice_id"]))["status"]) != ("committed", "paid")

  async def test_the_sale_a_deferring_company_had_not_booked_is_named(self, world: CommitWorld) -> None:
    await world.settings(defer_invoice_booking=True)
    invoice = await world.invoice(remaining_amount=1250, invoice_date=date(2026, 5, 4), due_date=date(2026, 6, 3))
    row = await world.transaction(1250, date(2026, 6, 10))
    data = await world.done("match_transaction_invoice", {"transaction_id": row, "invoice_id": invoice})
    assert await world.lines(data["sale_journal_entry_id"]) == {"1510": 1250, "2611": -250, "3001": -1000}

  async def outcome(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, **outcome: Any) -> Any:
    monkeypatch.setattr(invoices, "book_customer_bank_match", Calls({"ok": False, **outcome}))
    return await world.approve("match_transaction_invoice", {"transaction_id": MISSING, "invoice_id": MISSING})

  async def test_what_posted_before_the_payment_failed_is_named(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    posted = {"sale_journal_entry_id": "je-sale"}
    approved = await self.outcome(world, monkeypatch, code="MATCH_INVOICE_BOOKING_FAILED", partialPostedIds=posted)
    assert (approved.row["status"], approved.row["result_data"]["posted_ids"]) == ("failed_partial", posted)
    approved = await self.outcome(world, monkeypatch, code="BOOKKEEPING_ERROR", partialPostedIds=posted, error=ValueError("nej"))
    assert (approved.row["status"], approved.row["result_data"]["posted_ids"]) == ("failed_partial", posted)
    approved = await self.outcome(world, monkeypatch, code="BOOKKEEPING_ERROR", partialPostedIds=posted, error=AccountsNotInChartError(["3001"]))
    assert approved.row["status"] == "pending"


class TestVoucherLinks:
  async def test_settles_an_invoice_from_a_posted_verifikat(self, world: CommitWorld) -> None:
    invoice = await world.invoice(remaining_amount=1250)
    entry = await world.voucher(("1930", 1250, 0), ("1510", 0, 1250))
    data = await world.done("link_invoice_voucher", {"invoice_id": invoice, "journal_entry_id": entry})
    assert (data["invoice_status"], float(data["payment_amount"]), str(data["journal_entry_id"])) == ("paid", 1250, entry)
    assert await world.count("journal_entries") == 1

  async def test_only_the_staged_share_of_a_verifikat(self, world: CommitWorld) -> None:
    first, second = [await world.invoice(remaining_amount=1250, invoice_number=number) for number in ("F-1", "F-2")]
    entry = await world.voucher(("1930", 2000, 0), ("1510", 0, 2000))
    data = await world.done("link_invoice_voucher", {"invoice_id": first, "journal_entry_id": entry, "amount": 1250})
    assert float(data["payment_amount"]) == 1250
    for amount, status in (("750", 400), (1250, 400)):
      approved = await world.approve("link_invoice_voucher", {"invoice_id": second, "journal_entry_id": entry, "amount": amount})
      assert (approved.result["http_status"], approved.row["status"]) == (status, "rejected")
    assert (await world.row("invoices", second))["status"] == "sent"

  async def test_only_a_faktura_and_only_with_both_ids(self, world: CommitWorld) -> None:
    entry = await world.voucher(("1930", 1250, 0), ("1510", 0, 1250))
    quote = await world.invoice(document_type="quote")
    approved = await world.approve("link_invoice_voucher", {"invoice_id": quote, "journal_entry_id": entry})
    assert approved.refusal[0::2] == (409, "rejected")
    for operation_type in ("link_invoice_voucher", "link_supplier_invoice_voucher"):
      assert (await world.approve(operation_type, {"journal_entry_id": entry})).refusal == (400, None, "rejected")

  async def test_settles_a_supplier_invoice_once(self, world: CommitWorld) -> None:
    invoice = await world.supplier_invoice(status="approved", remaining_amount=1250)
    entry = await world.voucher(("2440", 1250, 0), ("1930", 0, 1250))
    params = {"supplier_invoice_id": invoice, "journal_entry_id": entry}
    assert (await world.approve("link_supplier_invoice_voucher", {**params, "amount": "1250"})).refusal == (400, None, "rejected")
    assert (await world.approve("link_supplier_invoice_voucher", {**params, "amount": 2000})).refusal[0::2] == (400, "rejected")
    data = await world.done("link_supplier_invoice_voucher", params)
    assert (data["invoice_status"], float(data["remaining_amount"])) == ("paid", 0)
    assert (await world.approve("link_supplier_invoice_voucher", params)).row["status"] == "rejected"
    gone = await world.approve("link_supplier_invoice_voucher", {**params, "supplier_invoice_id": MISSING})
    assert gone.refusal[0::2] == (404, "rejected")


class TestRegisterBooked:
  """mode 'register_booked': the register row of an invoice a verifikat already books."""

  async def sale(self, world: CommitWorld) -> dict[str, Any]:
    entry = await world.voucher(("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250), day="2026-05-04")
    dates = {"invoice_date": "2026-05-04", "due_date": "2026-06-03"}
    return {"mode": "register_booked", "invoice_number": "A-1001", **dates, "journal_entry_id": entry, "total": 1250, "remaining_amount": 1250}

  async def test_registers_the_invoice_and_books_nothing(self, world: CommitWorld) -> None:
    params = {**await self.sale(world), "customer_id": await world.customer()}
    data = await world.done("create_invoice", params)
    row = await world.row("invoices", data["invoice_id"])
    assert (row["invoice_number"], str(row["journal_entry_id"]), float(row["remaining_amount"])) == ("A-1001", params["journal_entry_id"], 1250)
    assert await world.count("journal_entries") == 1

  async def test_dates_what_was_paid_before(self, world: CommitWorld) -> None:
    params = {**await self.sale(world), "customer_id": await world.customer(), "remaining_amount": 250, "balance_as_of": "2026-06-30"}
    data = await world.done("create_invoice", params)
    assert (data["status"], float(data["remaining_amount"])) == ("partially_paid", 250)
    rows = await scalars(world.session, "SELECT row_to_json(p) FROM invoice_payments p WHERE invoice_id = CAST(:id AS uuid)", id=str(data["invoice_id"]))
    assert [(float(row["amount"]), row["journal_entry_id"]) for row in rows] == [(1000, None)]

  async def test_refuses_a_reversed_verifikat_and_tampered_params(self, world: CommitWorld) -> None:
    params = {**await self.sale(world), "customer_id": await world.customer()}
    assert (await world.approve("create_invoice", {**params, "journal_entry_id": "nej"})).refusal[0::2] == (400, "rejected")
    await world.done("reverse_entry", {"entry_id": params["journal_entry_id"]})
    approved = await world.approve("create_invoice", params)
    assert (bool(approved.result["code"]), approved.row["status"], await world.count("invoices")) == (True, "rejected", 0)

  async def test_a_supplier_invoice_the_same_way(self, world: CommitWorld) -> None:
    entry = await world.voucher(("5410", 1000, 0), ("2641", 250, 0), ("2440", 0, 1250), day="2026-05-04")
    supplier = (await world.done("create_supplier", {"name": "Telia", "supplier_type": "swedish_business"}))["supplier_id"]
    params = {
      "mode": "register_booked",
      "supplier_id": str(supplier),
      "supplier_invoice_number": "77",
      "journal_entry_id": entry,
      "invoice_date": "2026-05-04",
      "due_date": "2026-06-03",
      "total": 1250,
      "remaining_amount": 1250,
    }
    assert (await world.approve("create_supplier_invoice_from_inbox", {**params, "total": "x"})).refusal[0::2] == (400, "rejected")
    data = await world.done("create_supplier_invoice_from_inbox", params)
    row = await world.row("supplier_invoices", data["supplier_invoice_id"])
    assert (row["supplier_invoice_number"], str(row["registration_journal_entry_id"]), data["arrival_number"]) == ("77", entry, row["arrival_number"])
    assert await world.count("journal_entries") == 1


class TestSupplierInvoices:
  async def staged(self, world: CommitWorld, **params: Any) -> dict[str, Any]:
    supplier = (await world.done("create_supplier", {"name": "Telia", "supplier_type": "swedish_business"}))["supplier_id"]
    item = {"description": "Abonnemang", "quantity": 1, "unit_price": 1000, "line_total": 1000, "vat_rate": 0.25, "vat_amount": 250, "account_number": "5410"}
    return {
      "inbox_item_id": await world.inbox_item(document_id=await world.document()),
      "supplier_id": str(supplier),
      "supplier_invoice_number": "4711",
      "invoice_date": "2026-05-04",
      "due_date": "2026-06-03",
      "currency": "SEK",
      "vat_treatment": "standard_25",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "items": [item],
      **params,
    }

  async def test_registers_the_document_once(self, world: CommitWorld) -> None:
    params = await self.staged(world)
    data = await world.done("create_supplier_invoice_from_inbox", params)
    row = await world.row("supplier_invoices", data["supplier_invoice_id"])
    assert (float(row["total"]), float(row["total_sek"]), row["arrival_number"]) == (1250, 1250, data["arrival_number"])
    assert await world.lines(data["registration_journal_entry_id"]) == {"2440": -1250, "2641": 250, "5410": 1000}
    again = await world.done("create_supplier_invoice_from_inbox", params)
    assert (str(again["supplier_invoice_id"]), again["idempotent"]) == (str(data["supplier_invoice_id"]), True)
    assert await world.count("supplier_invoices") == 1

  async def test_refuses_what_was_staged_wrong(self, world: CommitWorld) -> None:
    assert (await world.approve("create_supplier_invoice_from_inbox", {})).refusal == (400, "SI_CREATE_INVALID_INPUT", "rejected")
    params = await self.staged(world, total="x")
    assert (await world.approve("create_supplier_invoice_from_inbox", params)).refusal == (400, None, "rejected")
    params = await self.staged(world, inbox_item_id=MISSING)
    assert (await world.approve("create_supplier_invoice_from_inbox", params)).refusal[0::2] == (404, "rejected")

  async def test_a_foreign_invoice_uses_the_staged_rate_or_the_days(self, world: CommitWorld, riksbank: Riksbank) -> None:
    data = await world.done("create_supplier_invoice_from_inbox", await self.staged(world, currency="EUR", exchange_rate=10))
    assert (float((await world.row("supplier_invoices", data["supplier_invoice_id"]))["total_sek"]), riksbank.urls) == (12500, [])
    data = await world.done("create_supplier_invoice_from_inbox", await self.staged(world, currency="EUR"))
    assert float((await world.row("supplier_invoices", data["supplier_invoice_id"]))["total_sek"]) == 14375

  async def test_no_rate_draws_no_arrival_number(self, world: CommitWorld, riksbank: Riksbank) -> None:
    riksbank.observations = []
    approved = await world.approve("create_supplier_invoice_from_inbox", await self.staged(world, currency="EUR"))
    assert approved.row["status"] == "rejected"
    riksbank.status = 429
    approved = await world.approve("create_supplier_invoice_from_inbox", await self.staged(world, currency="USD"))
    assert (approved.result["http_status"], approved.row["status"], await world.count("supplier_invoices")) == (503, "pending", 0)

  async def test_attests_it(self, world: CommitWorld) -> None:
    invoice = await world.supplier_invoice(due_date=date(2099, 1, 1))
    data = await world.done("approve_supplier_invoice", {"supplier_invoice_id": invoice})
    assert (data["status"], data["attested"], data["attest_remaining_user_ids"]) == ("approved", True, [])
    approved = await world.approve("approve_supplier_invoice", {"supplier_invoice_id": invoice})
    assert approved.row["status"] == "rejected"
    assert (await world.approve("approve_supplier_invoice", {})).refusal == (400, None, "rejected")

  @pytest.mark.parametrize("batch", [None, object()])
  async def test_an_attest_takes_part_in_the_bulk_approvals_one_notice(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch, batch: object | None) -> None:
    attest = Calls(RuntimeError("nej"))
    monkeypatch.setattr(invoices, "approve_supplier_invoice", attest)
    for _ in range(2):
      await world.approve("approve_supplier_invoice", {"supplier_invoice_id": MISSING}, **({"attest_decisions": batch} if batch else {}))
    assert [call[1]["decisions"] for call in attest.seen] == [batch, batch]

  async def test_credits_it_on_the_staged_date(self, world: CommitWorld) -> None:
    data = await world.done("create_supplier_invoice_from_inbox", await self.staged(world))
    invoice = str(data["supplier_invoice_id"])
    bad = await world.approve("credit_supplier_invoice", {"supplier_invoice_id": invoice, "credit_date": "igår"})
    assert bad.refusal == (400, "VALIDATION_ERROR", "rejected")
    credited = await world.done("credit_supplier_invoice", {"supplier_invoice_id": invoice, "credit_date": "2026-06-15"})
    assert str((await world.row("journal_entries", credited["journal_entry_id"]))["entry_date"]) == "2026-06-15"
    assert await world.lines(credited["journal_entry_id"]) == {"2440": 1250, "2641": -250, "5410": -1000}
    assert (await world.approve("credit_supplier_invoice", {"supplier_invoice_id": MISSING})).refusal[0::2] == (404, "rejected")
    assert (await world.approve("credit_supplier_invoice", {})).refusal == (400, None, "rejected")


class TestRotRutPayouts:
  async def test_passes_the_staged_requests_and_answers_what_was_settled(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    requests = [{"id": "r1", "status": "paid"}]
    settle = Calls({"ok": True, "journalEntryId": "je-1", "amount": Decimal(5000), "requests": requests})
    monkeypatch.setattr(invoices, "match_transaction_to_rot_rut_payout", settle)
    data = await world.done("settle_rot_rut_payout", {"transaction_id": "t1", "request_ids": ["r1"]})
    assert (data["journal_entry_id"], data["request_statuses"]) == ("je-1", ["paid"])
    assert settle.seen[0][0][3] == {"transactionId": "t1", "requestIds": ["r1"]}
    assert (await world.approve("settle_rot_rut_payout", {"transaction_id": "t1"})).refusal == (400, None, "rejected")

  async def test_a_failure_after_the_verifikat_names_it(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    for outcome in (
      {"kind": "code", "code": "ROT_RUT_PAYOUT_MATCH_RACE", "details": {"journal_entry_id": "je-1"}},
      {"kind": "db", "error": RuntimeError("nej"), "stage": "link", "journalEntryId": "je-1"},
    ):
      monkeypatch.setattr(invoices, "match_transaction_to_rot_rut_payout", Calls({"ok": False, **outcome}))
      approved = await world.approve("settle_rot_rut_payout", {"transaction_id": "t1", "request_ids": ["r1"]})
      assert (approved.row["status"], approved.row["result_data"]["posted_ids"]) == ("failed_partial", {"journal_entry_id": "je-1"})

  async def test_links_a_payout_verifikat(self, world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    link = Calls({"ok": True, "result": {"already_linked": False, "rounding": None}})
    monkeypatch.setattr(invoices, "link_rot_rut_payout_voucher", link)
    data = await world.done("link_rot_rut_payout_voucher", {"journal_entry_id": "je-1", "request_ids": ["r1"]})
    assert data == {"journal_entry_id": "je-1", "request_ids": ["r1"], "already_linked": False, "rounding": 0}
    assert (await world.approve("link_rot_rut_payout_voucher", {"journal_entry_id": "je-1"})).refusal == (400, None, "rejected")
