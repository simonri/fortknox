"""The invoice editor's browser reads and its send-confirm voucher (api.invoices.editor_reads, invoicing.web.04): each
answers what the supabase-js query (or proposeDraftSendLines) handed the editor, for the active company only."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import editor_reads
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, set_role
from api.tests.invoicing.test_rot_rut_payout_recognition import PAYMENT_WITH_1513, Books
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _item(session: AsyncSession, invoice: UUID, sort_order: int, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "invoice_id": invoice,
    "sort_order": sort_order,
    "description": "Arbete",
    "quantity": Decimal(1),
    "unit": "st",
    "unit_price": Decimal(10000),
    "line_total": Decimal(10000),
    "vat_rate": Decimal(25),
    **columns,
  }
  await session.execute(text(f"INSERT INTO invoice_items ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def _deduction_invoice(session: AsyncSession, company: UUID, user: User, customer: UUID, number: str, **columns: Any) -> UUID:
  invoice = await insert_invoice(
    session, company, user.id, customer_id=customer, invoice_number=number, status=columns.pop("status", "sent"), deduction_total=Decimal(3000), **columns
  )
  await _item(session, invoice, 1, deduction_type="rot", deduction_amount=Decimal(3000), work_type="bygg")
  return invoice


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("GET", "/invoices/count"),
    ("GET", "/invoices/deduction-history?customer_id=33333333-3333-4333-8333-333333333333"),
    ("POST", "/invoices/editor/voucher-preview"),
    ("POST", "/invoices/editor/cash-voucher-preview"),
    ("GET", "/invoices/paid-at-issue-accounts"),
    ("POST", "/invoices/payment-proposal"),
    ("POST", "/invoices/send-proposal"),
    ("GET", "/invoices/44444444-4444-4444-8444-444444444444/deduction-share-booked?credit_date=2026-10-01"),
    ("POST", "/invoices/editor/credit-note-voucher-preview"),
  ],
)
async def test_every_route_answers_401_without_a_signed_in_user(app: FastAPI, company: UUID, method: str, path: str) -> None:
  assert (await anonymous(app, method, path)).status_code == 401


class TestInvoiceCount:
  async def test_counts_every_invoice_of_the_active_company_only(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await client.get("/invoices/count")).json() == {"data": {"count": 0}}
    await insert_invoice(session, company, user.id)
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1", document_type="quote")
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_invoice(session, other, user.id)

    assert (await client.get("/invoices/count")).json() == {"data": {"count": 2}}

  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, company: UUID) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
      raise editor_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(editor_reads, "text", boom)
      assert (await client.get("/invoices/count")).status_code == 500


class TestDeductionHistory:
  async def test_returns_the_customers_issued_deduction_invoices_with_their_lines_as_numbers(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, name="Kund")
    paid = await _deduction_invoice(session, company, user, customer, "F1", paid_at=datetime(2026, 1, 10, tzinfo=UTC))
    foreign = await _deduction_invoice(session, company, user, customer, "F2", currency="EUR", exchange_rate=Decimal("11.25"))

    rows = (await client.get(f"/invoices/deduction-history?customer_id={customer}")).json()["data"]

    assert {r["id"] for r in rows} == {str(paid), str(foreign)}
    assert [r["id"] for r in rows] == sorted(r["id"] for r in rows)
    by_id = {r["id"]: r for r in rows}
    assert set(by_id[str(paid)]) == {"id", "currency", "exchange_rate", "paid_at", "invoice_date", "invoice_items"}
    assert by_id[str(paid)]["paid_at"].startswith("2026-01-10")
    assert by_id[str(paid)]["invoice_date"] == date(2026, 5, 1).isoformat()
    assert by_id[str(foreign)]["currency"] == "EUR"
    # JSON numbers, as PostgREST carried them: the browser's `typeof rate === 'number'` and the sums depend on it.
    assert by_id[str(foreign)]["exchange_rate"] == 11.25
    assert isinstance(by_id[str(foreign)]["exchange_rate"], float)
    assert by_id[str(foreign)]["invoice_items"] == [{"deduction_type": "rot", "deduction_amount": 3000}]
    assert isinstance(by_id[str(foreign)]["invoice_items"][0]["deduction_amount"], int | float)

  async def test_filters_out_what_the_supabase_query_filtered_out(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, name="Kund")
    other_customer = await insert_customer(session, company, user.id, name="Annan")
    kept = await _deduction_invoice(session, company, user, customer, "F1")
    for status in ("draft", "cancelled", "credited"):
      await _deduction_invoice(session, company, user, customer, f"S-{status}", status=status)
    await _deduction_invoice(session, company, user, other_customer, "F-other")
    await _deduction_invoice(session, company, user, customer, "Q1", document_type="quote")
    await _deduction_invoice(session, company, user, customer, "K1", credited_invoice_id=kept)
    no_deduction = await insert_invoice(session, company, user.id, customer_id=customer, invoice_number="F-none", status="sent")
    await _item(session, no_deduction, 1)
    other = await make_company(session, user, name="Other AB", active=False)
    other_cust = await insert_customer(session, other, user.id, name="Kund")
    await _deduction_invoice(session, other, user, other_cust, "F-x")

    rows = (await client.get(f"/invoices/deduction-history?customer_id={customer}")).json()["data"]
    assert [r["id"] for r in rows] == [str(kept)]
    assert (await client.get(f"/invoices/deduction-history?customer_id={other_cust}")).json() == {"data": []}

  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/invoices/deduction-history?customer_id=not-a-uuid")).status_code == 500


class TestEditorVoucherPreview:
  _BODY: dict[str, Any] = {
    "invoiceNumber": None,
    "invoiceDate": "2026-10-26",
    "currency": "SEK",
    "vatTreatment": "standard_25",
    "vatRegistered": True,
    "defaultVatRate": 25,
    "items": [{"line_type": "product", "quantity": 2, "unit_price": 500, "vat_rate": 25}],
    "defaultDimensions": None,
    "entityType": "aktiebolag",
  }

  async def test_proposes_the_lines_proposeDraftSendLines_proposed(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/invoices/editor/voucher-preview", json=self._BODY)
    assert response.status_code == 200
    assert response.json() == {"data": editor_reads.propose_draft_send_lines(self._BODY), "accrual_dates": []}
    lines = response.json()["data"]
    assert sum(float(line["debit_amount"] or 0) for line in lines) == sum(float(line["credit_amount"] or 0) for line in lines) == 1250

  async def test_a_foreign_currency_proposes_nothing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/invoices/editor/voucher-preview", json={**self._BODY, "currency": "EUR"})).json() == {
      "data": [],
      "accrual_dates": [],
    }

  async def test_a_body_without_the_input_answers_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/invoices/editor/voucher-preview", json={"currency": "SEK"})).status_code == 400
    assert (await client.post("/invoices/editor/voucher-preview", content=b"not json")).status_code == 400

  async def test_answers_the_periodisering_dates_with_the_lines(self, client: httpx.AsyncClient, company: UUID) -> None:
    item = {**self._BODY["items"][0], "accrual_period_start": "2026-11-01", "accrual_period_end": "2026-12-31"}
    body = (await client.post("/invoices/editor/voucher-preview", json={**self._BODY, "items": [item]})).json()
    assert body["accrual_dates"] == ["2026-11-01", "2026-12-01"]
    assert body["data"][1]["account_number"] == "2970"

  async def test_answers_the_invoicing_only_role(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "invoicer")
    assert (await client.post("/invoices/editor/voucher-preview", json=self._BODY)).status_code == 200
    assert (await client.get("/invoices/count")).status_code == 200

  async def test_the_cash_preview_books_to_the_chosen_account(self, client: httpx.AsyncClient, company: UUID) -> None:
    path = "/invoices/editor/cash-voucher-preview"
    response = await client.post(path, json={**self._BODY, "settlementAccountNumber": "1940", "deferDeductionShare": True})
    assert response.status_code == 200
    assert response.json()["data"] == [
      {"account_number": "1940", "debit_amount": 1250, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 1000},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 250},
    ]
    assert (await client.post(path, json=self._BODY)).status_code == 400


class TestPaidAtIssueAccounts:
  """Port of src/app/api/invoices/paid-at-issue-accounts/__tests__/route.test.ts (8 cases; the 401 above): crm#2323 and
  crm#2324, over real webshop_store_settings and webshop_orders rows."""

  _PATH = "/invoices/paid-at-issue-accounts"
  _KLARNA: dict[str, Any] = {"mode": "book", "account": "1517"}

  async def _stores(self, session: AsyncSession, company: UUID, user: User) -> None:
    for platform, scope, account_map in (
      ("woocommerce", "butik.example.se", {"klarna": self._KLARNA, "swish": {"mode": "book", "account": "1930"}, "bacs": {"mode": "invoice"}}),
      ("shopify", "butik-2", {"klarna": self._KLARNA, "stripe": {"mode": "book", "account": "1518"}}),
    ):
      await session.execute(
        text("""INSERT INTO webshop_store_settings (company_id, user_id, platform, store_scope, payment_method_account_map)
            VALUES (:c, :u, :platform, :scope, CAST(:map AS jsonb))"""),
        {"c": company, "u": user.id, "platform": platform, "scope": scope, "map": json.dumps(account_map)},
      )

  async def _order(self, session: AsyncSession, company: UUID, user: User, *, method: str = "klarna", is_paid: bool = True) -> UUID:
    invoice = await insert_invoice(session, company, user.id, status="draft")
    await session.execute(
      text("""INSERT INTO webshop_orders (company_id, user_id, platform, store_scope, row_type, external_id, platform_order_id, order_number, status,
          is_paid, order_date, currency, total, payment_method, invoice_id)
          VALUES (:c, :u, 'woocommerce', 'butik.example.se', 'order', 'o-1', 'o-1', '1', 'processing', :paid, '2026-10-01', 'SEK', 125, :method, :i)"""),
      {"c": company, "u": user.id, "paid": is_paid, "method": method, "i": invoice},
    )
    return invoice

  async def _order_account(self, client: httpx.AsyncClient, invoice: UUID) -> str | None:
    response = await client.get(self._PATH, params={"invoice_id": str(invoice)})
    assert response.status_code == 200
    return response.json()["data"]["order_account"]

  async def test_400_for_an_invoice_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(self._PATH, params={"invoice_id": "nope"})).status_code == 400

  async def test_lists_every_account_the_companys_stores_book_a_payment_method_to_once_each_sorted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self._stores(session, company, user)
    other = await make_company(session, user, name="Annat AB", active=False)
    await session.execute(
      text("""INSERT INTO webshop_store_settings (company_id, user_id, platform, store_scope, payment_method_account_map)
          VALUES (:c, :u, 'woocommerce', 'annan', '{"x": {"mode": "book", "account": "1519"}}')"""),
      {"c": other, "u": user.id},
    )
    assert (await client.get(self._PATH)).json() == {"data": {"provider_accounts": ["1517", "1518", "1930"], "order_account": None}}

  @pytest.mark.parametrize(
    ("method", "is_paid", "account"), [("klarna", True, "1517"), ("paypal", True, "1686"), ("klarna", False, None), ("bacs", True, None)]
  )
  async def test_defaults_to_the_account_the_orders_store_books_its_payment_method_to(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, method: str, is_paid: bool, account: str | None
  ) -> None:
    await self._stores(session, company, user)
    assert await self._order_account(client, await self._order(session, company, user, method=method, is_paid=is_paid)) == account

  async def test_gives_no_default_when_the_invoice_was_not_made_from_an_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self._stores(session, company, user)
    assert await self._order_account(client, await insert_invoice(session, company, user.id, status="draft")) is None

  async def test_answers_500_when_the_stores_cannot_be_read(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_: Any) -> list[str]:
      raise DBAPIError("SELECT", {}, Exception("boom"))

    monkeypatch.setattr(editor_reads, "load_paid_at_issue_provider_accounts", boom)
    assert (await client.get(self._PATH)).status_code == 500


class TestPaymentProposal:
  _INVOICE: dict[str, Any] = {
    "id": "44444444-4444-4444-8444-444444444444",
    "invoice_number": "F-7",
    "customer_name": "Kund AB",
    "total": 1250,
    "total_sek": None,
    "subtotal": 1000,
    "subtotal_sek": None,
    "vat_amount": 250,
    "vat_amount_sek": None,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "delivery_country": None,
    "items": [{"line_type": "product", "description": "Arbete", "quantity": 2, "unit_price": 500, "vat_rate": 25, "line_total": 1000, "vat_amount": 250}],
    "default_dimensions": None,
    "ore_rounding": None,
    "deduction_total": 0,
    "deduction_reclaimed_total": 0,
    "paid_amount": 0,
    "remaining_amount": None,
  }

  def _body(self, **overrides: Any) -> dict[str, Any]:
    return {
      "invoice": self._INVOICE,
      "accountingMethod": "accrual",
      "entityType": "aktiebolag",
      "paymentAccount": "1930",
      "companyOreRounding": True,
      **overrides,
    }

  async def test_accrual_clears_the_receivable_to_the_chosen_bank_account(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post("/invoices/payment-proposal", json=self._body(paymentAccount="1940"))
    assert response.status_code == 200
    assert response.json() == {
      "data": [
        {"account_number": "1940", "debit_amount": "1250", "credit_amount": "", "line_description": "Betalning faktura F-7"},
        {"account_number": "1510", "debit_amount": "", "credit_amount": "1250", "line_description": "Betalning faktura F-7"},
      ]
    }

  async def test_cash_proposes_the_kontantmetoden_entry_proposePaymentLines_proposed(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = self._body(accountingMethod="cash")
    response = await client.post("/invoices/payment-proposal", json=body)
    assert response.status_code == 200
    lines = response.json()["data"]
    assert lines == editor_reads.propose_payment_lines(body)
    assert lines[0]["account_number"] == "1930"
    assert sum(float(line["debit_amount"] or 0) for line in lines) == sum(float(line["credit_amount"] or 0) for line in lines) == 1250
    assert "1510" not in {line["account_number"] for line in lines}

  async def test_a_foreign_invoice_without_a_rate_answers_the_fx_missing_envelope(self, client: httpx.AsyncClient, company: UUID) -> None:
    invoice = {**self._INVOICE, "currency": "EUR", "deduction_total": 300}
    response = await client.post("/invoices/payment-proposal", json=self._body(invoice=invoice))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVOICE_FX_RATE_MISSING"
    assert response.json()["error"]["message"].startswith("Fakturan är i utländsk valuta men saknar växelkurs.")

  async def test_clears_what_the_ledger_carries_when_the_dialog_names_it(self, client: httpx.AsyncClient, company: UUID) -> None:
    invoice = {**self._INVOICE, "currency": "EUR", "exchange_rate": 11.123, "total": 176.7, "subtotal": 141.36, "vat_amount": 35.34, "carried_sek": 1965.44}
    response = await client.post("/invoices/payment-proposal", json=self._body(invoice=invoice))
    by_account = {line["account_number"]: line for line in response.json()["data"]}
    assert by_account["1510"]["credit_amount"] == "1965.44"

  async def test_a_body_without_the_input_answers_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/invoices/payment-proposal", json={"invoice": self._INVOICE})).status_code == 400
    assert (await client.post("/invoices/payment-proposal", json=self._body(accountingMethod="kassa"))).status_code == 400
    assert (await client.post("/invoices/payment-proposal", json=self._body(invoice={"total": 1}))).status_code == 400
    assert (await client.post("/invoices/payment-proposal", json=self._body(paymentAccount=None))).status_code == 400
    assert (await client.post("/invoices/payment-proposal", content=b"not json")).status_code == 400


_SEND_INVOICE: dict[str, Any] = {
  "id": "55555555-5555-4555-8555-555555555555",
  "invoice_number": "F-9",
  "total": 1250,
  "total_sek": None,
  "subtotal": 1000,
  "subtotal_sek": None,
  "vat_amount": 250,
  "vat_amount_sek": None,
  "currency": "SEK",
  "exchange_rate": None,
  "vat_treatment": "standard_25",
  "delivery_country": None,
  "credited_invoice_id": None,
  "customer": {"name": "Kund AB"},
  "items": [
    {"id": "i1", "line_type": "product", "description": "Arbete", "quantity": 2, "unit_price": 500, "vat_rate": 25, "line_total": 1000, "vat_amount": 250}
  ],
  "default_dimensions": None,
}


class TestSendProposal:
  """POST /invoices/send-proposal: proposeSendLines for SendInvoiceDialog (invoicing.web.06)."""

  async def test_proposes_the_registration_rows_proposeSendLines_proposed(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = {"invoice": _SEND_INVOICE, "entityType": "aktiebolag"}
    response = await client.post("/invoices/send-proposal", json=body)
    assert response.status_code == 200
    lines = response.json()["data"]
    assert lines == editor_reads.propose_send_lines(body)
    by_account = {line["account_number"]: line for line in lines}
    assert by_account["1510"]["debit_amount"] == "1250"
    assert by_account["2611"]["credit_amount"] == "250"
    assert sum(float(line["debit_amount"] or 0) for line in lines) == sum(float(line["credit_amount"] or 0) for line in lines) == 1250

  async def test_a_credit_note_proposes_the_reversal(self, client: httpx.AsyncClient, company: UUID) -> None:
    credit = {
      **_SEND_INVOICE,
      "invoice_number": "KR-F-9",
      "credited_invoice_id": "66666666-6666-4666-8666-666666666666",
      "total": -1250,
      "subtotal": -1000,
      "vat_amount": -250,
      "items": [{**_SEND_INVOICE["items"][0], "quantity": -2, "line_total": -1000, "vat_amount": -250}],
    }
    lines = (await client.post("/invoices/send-proposal", json={"invoice": credit, "entityType": "aktiebolag"})).json()["data"]
    by_account = {line["account_number"]: line for line in lines}
    assert by_account["1510"]["credit_amount"] == "1250"
    assert by_account["2611"]["debit_amount"] == "250"

  async def test_answers_the_invoicing_only_role(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "invoicer")
    response = await client.post("/invoices/send-proposal", json={"invoice": _SEND_INVOICE, "entityType": "aktiebolag"})
    assert response.status_code == 200

  async def test_a_foreign_invoice_without_a_rate_proposes_nothing(self, client: httpx.AsyncClient, company: UUID) -> None:
    invoice = {**_SEND_INVOICE, "currency": "EUR"}
    response = await client.post("/invoices/send-proposal", json={"invoice": invoice, "entityType": "aktiebolag"})
    assert response.status_code == 200
    assert response.json() == {"data": []}

  async def test_a_body_without_the_input_answers_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/invoices/send-proposal", json={"invoice": _SEND_INVOICE})).status_code == 400
    assert (await client.post("/invoices/send-proposal", json={"invoice": {"total": 1}, "entityType": "aktiebolag"})).status_code == 400
    assert (await client.post("/invoices/send-proposal", content=b"not json")).status_code == 400


class TestDeductionShareBooked:
  """GET /invoices/{id}/deduction-share-booked: getDeductionShareBookedByPayout for SendInvoiceDialog (invoicing.delta.06)."""

  @staticmethod
  async def _get(client: httpx.AsyncClient, invoice: UUID, credit_date: str = "2026-10-10") -> httpx.Response:
    return await client.get(f"/invoices/{invoice}/deduction-share-booked", params={"credit_date": credit_date})

  async def test_0_before_any_payout_and_null_when_the_payment_booked_the_whole_share(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    books = Books(session, company, user)
    await books.open()
    two_steps, _ = await books.invoice()
    one_step, _ = await books.invoice("1043", payment=PAYMENT_WITH_1513)
    response = await self._get(client, two_steps)
    assert (response.status_code, response.json()) == (200, {"data": {"booked_sek": 0}})
    assert (await self._get(client, one_step)).json() == {"data": {"booked_sek": None}}

  async def test_answers_what_the_payout_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    books = Books(session, company, user)
    await books.open()
    invoice, _ = await books.invoice()
    payout = await books.entry([("1930", 3750, 0), ("3001", 0, 3000), ("2611", 0, 750)])
    await session.execute(
      text("UPDATE rot_rut_payout_requests SET status = 'paid', decided_total = 3750, settlement_journal_entry_id = :e WHERE company_id = :c"),
      {"e": payout, "c": company},
    )
    assert (await self._get(client, invoice)).json() == {"data": {"booked_sek": 3750}}

  async def test_404_for_another_companys_invoice(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    response = await self._get(client, await insert_invoice(session, other, user.id))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "INVOICE_NOT_FOUND"

  async def test_400_without_a_credit_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(f"/invoices/{uuid4()}/deduction-share-booked")).status_code == 400


class TestCreditNoteVoucherPreview:
  """POST /invoices/editor/credit-note-voucher-preview: proposeCreditNoteSendLines for CreditNoteEditor (web.06)."""

  def _original(self, **overrides: Any) -> dict[str, Any]:
    return {
      **_SEND_INVOICE,
      "status": "sent",
      "external_invoice_number": None,
      "items": [{**_SEND_INVOICE["items"][0], "unit": "st", "sort_order": 0}],
      **overrides,
    }

  async def test_proposes_the_reversal_of_the_original(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = {"original": self._original(), "entityType": "aktiebolag", "today": "2026-10-05"}
    response = await client.post("/invoices/editor/credit-note-voucher-preview", json=body)
    assert response.status_code == 200
    lines = response.json()["data"]
    assert lines == editor_reads.propose_credit_note_send_lines(body["original"], {"entityType": "aktiebolag", "today": "2026-10-05"})
    by_account = {line["account_number"]: line for line in lines}
    assert by_account["1510"]["credit_amount"] == "1250"
    assert by_account["2611"]["debit_amount"] == "250"

  async def test_an_original_without_a_number_proposes_nothing(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = {"original": self._original(invoice_number=None), "entityType": "aktiebolag", "today": "2026-10-05"}
    assert (await client.post("/invoices/editor/credit-note-voucher-preview", json=body)).json() == {"data": []}

  async def test_a_foreign_original_without_a_rate_proposes_nothing(self, client: httpx.AsyncClient, company: UUID) -> None:
    body = {"original": self._original(currency="EUR"), "entityType": "aktiebolag", "today": "2026-10-05"}
    assert (await client.post("/invoices/editor/credit-note-voucher-preview", json=body)).json() == {"data": []}

  async def test_a_body_without_the_input_answers_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    path = "/invoices/editor/credit-note-voucher-preview"
    assert (await client.post(path, json={"original": self._original(), "entityType": "aktiebolag"})).status_code == 400
    assert (
      await client.post(path, json={"original": {**self._original(), "items": None}, "entityType": "aktiebolag", "today": "2026-10-05"})
    ).status_code == 400
    assert (await client.post(path, content=b"not json")).status_code == 400
