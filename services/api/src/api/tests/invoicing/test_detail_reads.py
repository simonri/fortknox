"""The invoice detail page's browser reads (api.invoices.detail_reads, invoicing.web.01 and delta.01): each answers what
the supabase-js query handed the page, for the active company only."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import detail_reads
from api.models.user import User
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import insert_customer, insert_draft_entry, insert_invoice, set_role
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert(session: AsyncSession, table: str, **values: Any) -> UUID:
  values = {"id": uuid4(), **values}
  await session.execute(text(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def _item(session: AsyncSession, invoice: UUID, sort_order: int, description: str) -> UUID:
  return await _insert(
    session,
    "invoice_items",
    invoice_id=invoice,
    sort_order=sort_order,
    description=description,
    quantity=Decimal(1),
    unit="st",
    unit_price=Decimal(100),
    line_total=Decimal(100),
    vat_rate=Decimal(25),
  )


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("GET", "/invoices/{id}"),
    ("GET", "/invoices/{id}/reminders"),
    ("GET", "/invoices/{id}/payments"),
    ("GET", "/invoices/{id}/rot-rut-payout-items"),
    ("GET", "/invoices/{id}/payment-vouchers"),
    ("GET", "/invoices/{id}/booked-ore"),
    ("GET", "/invoices/{id}/related"),
  ],
)
async def test_every_route_answers_401_without_a_signed_in_user(app: FastAPI, company: UUID, method: str, path: str) -> None:
  assert (await anonymous(app, method, path.format(id=uuid4()))).status_code == 401


class TestGetInvoice:
  async def test_returns_the_row_with_its_customer_and_lines_in_display_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id, name="Kund AB", email="kund@example.se")
    invoice = await insert_invoice(session, company, user.id, customer_id=customer, invoice_number="F1001", status="sent")
    await _item(session, invoice, 2, "Andra raden")
    await _item(session, invoice, 1, "Första raden")

    response = await client.get(f"/invoices/{invoice}")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == str(invoice)
    assert data["invoice_number"] == "F1001"
    assert data["total"] == 12500
    assert data["customer"]["name"] == "Kund AB"
    assert [i["description"] for i in data["items"]] == ["Första raden", "Andra raden"]

  async def test_a_deleted_customer_reads_as_null(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, customer_id=None)
    data = (await client.get(f"/invoices/{invoice}")).json()["data"]
    assert data["customer"] is None
    assert data["items"] == []

  async def test_returns_404_for_another_companys_invoice(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice = await insert_invoice(session, other, user.id)
    response = await client.get(f"/invoices/{invoice}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "INVOICE_NOT_FOUND"

  async def test_an_id_that_is_not_a_uuid_never_reaches_the_read(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert not (await client.get("/invoices/not-a-uuid")).is_success

  async def test_the_single_segment_routes_of_the_router_stay_reachable(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/invoices/recurring")).status_code == 200
    assert (await client.get("/invoices/next-number")).status_code == 200


class TestReminderHistory:
  async def test_returns_the_history_columns_newest_first_and_never_the_action_token(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="overdue", invoice_number="F1")
    for level, day in ((1, 1), (2, 15)):
      await _insert(
        session,
        "invoice_reminders",
        invoice_id=invoice,
        user_id=user.id,
        company_id=company,
        reminder_level=level,
        email_to="kund@example.se",
        sent_at=date(2026, 6, day),
      )
    other_invoice = await insert_invoice(session, company, user.id, status="overdue", invoice_number="F2")
    await _insert(session, "invoice_reminders", invoice_id=other_invoice, user_id=user.id, company_id=company, reminder_level=3, email_to="x@example.se")

    rows = (await client.get(f"/invoices/{invoice}/reminders")).json()["data"]

    assert [r["reminder_level"] for r in rows] == [2, 1]
    assert set(rows[0]) == {"id", "reminder_level", "sent_at", "email_to", "response_type", "response_note"}

  async def test_a_reminder_that_never_went_out_is_not_history(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="overdue", invoice_number="F1")
    await _insert(
      session, "invoice_reminders", invoice_id=invoice, user_id=user.id, company_id=company, reminder_level=1, email_to="kund@example.se", sent_at=None
    )
    assert (await client.get(f"/invoices/{invoice}/reminders")).json() == {"data": []}

  async def test_another_companys_reminders_are_invisible(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice = await insert_invoice(session, other, user.id, status="overdue", invoice_number="F1")
    await _insert(session, "invoice_reminders", invoice_id=invoice, user_id=user.id, company_id=other, reminder_level=1, email_to="kund@example.se")
    assert (await client.get(f"/invoices/{invoice}/reminders")).json() == {"data": []}

  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id)

    async def boom(*_a: Any, **_k: Any) -> Any:
      raise detail_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(detail_reads, "_rows", boom)
      assert (await client.get(f"/invoices/{invoice}/reminders")).status_code == 500


class TestPaymentRows:
  async def test_returns_rows_oldest_first_with_the_voucher_embedded(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    entry = await insert_draft_entry(session, company, user.id, source_id=invoice)
    await _insert(
      session,
      "invoice_payments",
      invoice_id=invoice,
      user_id=user.id,
      company_id=company,
      payment_date=date(2026, 6, 20),
      amount=Decimal(500),
      journal_entry_id=entry,
    )
    await _insert(session, "invoice_payments", invoice_id=invoice, user_id=user.id, company_id=company, payment_date=date(2026, 6, 10), amount=Decimal(12000))

    rows = (await client.get(f"/invoices/{invoice}/payments")).json()["data"]

    assert [(r["payment_date"], r["amount"]) for r in rows] == [("2026-06-10", 12000), ("2026-06-20", 500)]
    assert "source" in rows[0]
    assert rows[0]["journal_entries"] is None
    assert rows[1]["journal_entry_id"] == str(entry)
    assert rows[1]["journal_entries"]["voucher_series"] == "A"
    assert isinstance(rows[1]["journal_entries"]["voucher_number"], int)


class TestPayoutItems:
  async def test_returns_the_items_with_their_request_for_the_company_only(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    request = await _insert(
      session,
      "rot_rut_payout_requests",
      company_id=company,
      user_id=user.id,
      deduction_type="rot",
      name="ROT 2026-07",
      status="submitted",
      requested_total=Decimal(3000),
      file_name="rot.xml",
    )
    await _insert(session, "rot_rut_payout_request_items", request_id=request, invoice_id=invoice, requested_amount=Decimal(3000))

    [row] = (await client.get(f"/invoices/{invoice}/rot-rut-payout-items")).json()["data"]

    assert row["requested_amount"] == 3000
    assert row["decided_amount"] is None
    assert row["request"]["status"] == "submitted"
    assert row["request"]["name"] == "ROT 2026-07"

    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_invoice(session, other, user.id, status="paid", invoice_number="F1")
    foreign_request = await _insert(
      session, "rot_rut_payout_requests", company_id=other, user_id=user.id, deduction_type="rut", name="RUT", requested_total=Decimal(100), file_name="rut.xml"
    )
    await _insert(session, "rot_rut_payout_request_items", request_id=foreign_request, invoice_id=foreign, requested_amount=Decimal(100))
    assert (await client.get(f"/invoices/{foreign}/rot-rut-payout-items")).json() == {"data": []}


class TestPaymentVouchers:
  async def test_returns_an_empty_list_when_nothing_is_keyed_on_the_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    assert (await client.get(f"/invoices/{invoice}/payment-vouchers")).json() == {"data": []}

  async def test_a_failed_lookup_answers_500_never_an_empty_list(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")

    async def failed(*_a: Any, **_k: Any) -> None:
      return None

    monkeypatch.setattr(detail_reads, "fetch_invoice_payment_vouchers", failed)
    assert (await client.get(f"/invoices/{invoice}/payment-vouchers")).status_code == 500


class TestCreditNoteBookedOre:
  """GET /invoices/{id}/booked-ore, the refund dialog's read: a credit of 999,75 whose verifikat booked Cr 1510."""

  async def note(self, session: AsyncSession, company: UUID, user: User, receivable: str) -> UUID:
    await insert_accounts(session, company, user.id, "1510", "2611", "3001", "3740")
    period = await insert_fiscal_period(session, user.id, company)
    credited = Decimal(receivable)
    ore = credited - Decimal("999.75")
    verifikat = await insert_posted_journal_entry(
      session,
      Seeded(user.id, company, period),
      voucher_number=1,
      entry_date=date(2026, 9, 10),
      source_type="credit_note",
      lines=(
        Line("3001", debit_amount=Decimal("799.80")),
        Line("2611", debit_amount=Decimal("199.95")),
        *([Line("3740", debit_amount=ore)] if ore else []),
        Line("1510", credit_amount=credited),
      ),
    )
    return await insert_invoice(
      session,
      company,
      user.id,
      status="sent",
      invoice_number="K-1",
      invoice_date=date(2026, 9, 10),
      journal_entry_id=verifikat,
      remaining_amount=0,
      subtotal=Decimal("-799.80"),
      vat_amount=Decimal("-199.95"),
      total=Decimal("-999.75"),
    )

  @pytest.mark.parametrize(("receivable", "booked_ore"), [("1000", 0.25), ("999.75", 0)])
  async def test_answers_what_the_verifikat_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, receivable: str, booked_ore: float
  ) -> None:
    note = await self.note(session, company, user, receivable)
    response = await client.get(f"/invoices/{note}/booked-ore")
    assert (response.status_code, response.json()) == (200, {"data": {"booked_ore": booked_ore}})

  async def test_a_credit_note_without_a_verifikat_answers_0(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    note = await insert_invoice(session, company, user.id, status="sent", invoice_number="K-1", total=Decimal("-999.75"))
    assert (await client.get(f"/invoices/{note}/booked-ore")).json() == {"data": {"booked_ore": 0}}

  async def test_404_for_another_companys_note_and_an_id_that_is_not_a_uuid(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    note = await insert_invoice(session, other, user.id)
    for path in (str(note), "not-a-uuid"):
      response = await client.get(f"/invoices/{path}/booked-ore")
      assert (response.status_code, response.json()["error"]["code"]) == (404, "INVOICE_NOT_FOUND")

  async def test_a_failed_read_answers_500_never_0(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    note = await self.note(session, company, user, "1000")

    async def boom(*_a: Any, **_k: Any) -> Any:
      raise detail_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    monkeypatch.setattr(detail_reads, "read_credit_note_booked_ore", boom)
    assert (await client.get(f"/invoices/{note}/booked-ore")).status_code == 500


class TestRelated:
  async def test_a_sent_invoice_reads_its_live_credit_note(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")
    await insert_invoice(session, company, user.id, status="cancelled", credited_invoice_id=invoice)
    credit = await insert_invoice(session, company, user.id, status="draft", invoice_number="K1", credited_invoice_id=invoice)

    data = (await client.get(f"/invoices/{invoice}/related")).json()["data"]

    assert data["credit_note"] == {"id": str(credit), "invoice_number": "K1", "status": "draft", "credit_undone_at": None}
    assert data["undone_credit_note"] is None
    assert data["original_invoice"] is None
    assert data["quote_invoices"] == []
    assert data["registration_voucher"] is None

  @pytest.mark.parametrize("status", ["sent", "partially_paid"])
  async def test_an_undone_credit_note_is_linked_apart_from_the_live_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, status: str
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status=status, invoice_number="F1")
    undone = await insert_invoice(session, company, user.id, status="cancelled", invoice_number="K1", credited_invoice_id=invoice)
    await session.execute(text("UPDATE invoices SET credit_undone_at = now() WHERE id = :id"), {"id": undone})

    data = (await client.get(f"/invoices/{invoice}/related")).json()["data"]

    assert data["credit_note"] is None
    assert data["undone_credit_note"]["id"] == str(undone)
    assert data["undone_credit_note"]["invoice_number"] == "K1"

  async def test_an_invoice_registered_from_the_books_reads_its_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    registered = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    entry = await insert_draft_entry(session, company, user.id, source_id=registered)
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :id"), {"e": entry, "id": registered})

    voucher = (await client.get(f"/invoices/{registered}/related")).json()["data"]["registration_voucher"]
    assert voucher == {"voucher_series": "A", "voucher_number": 1}

    await _item(session, registered, 1, "En rad")
    assert (await client.get(f"/invoices/{registered}/related")).json()["data"]["registration_voucher"] is None

  async def test_a_draft_reads_no_credit_note(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="draft")
    await insert_invoice(session, company, user.id, status="draft", credited_invoice_id=invoice)
    assert (await client.get(f"/invoices/{invoice}/related")).json()["data"]["credit_note"] is None

  async def test_a_credit_note_reads_its_original(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    original = await insert_invoice(session, company, user.id, status="credited", invoice_number="F7")
    credit = await insert_invoice(session, company, user.id, status="sent", invoice_number="K1", credited_invoice_id=original)

    data = (await client.get(f"/invoices/{credit}/related")).json()["data"]

    assert data["original_invoice"]["id"] == str(original)
    assert data["original_invoice"]["invoice_number"] == "F7"
    assert set(data["original_invoice"]) == {"id", "invoice_number", "status", "journal_entry_id", "paid_at", "paid_amount", "total"}
    assert data["credit_note"] is None

  async def test_a_quote_reads_its_live_invoices_and_order_and_an_invoice_its_source(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    quote = await insert_invoice(session, company, user.id, status="sent", invoice_number="O1", document_type="quote")
    invoiced = await insert_invoice(session, company, user.id, status="draft", invoice_number="F1", converted_from_id=quote)
    ordered_quote = await insert_invoice(session, company, user.id, status="sent", invoice_number="O2", document_type="quote")
    customer = await insert_customer(session, company, user.id)
    order = await _insert(
      session,
      "sales_orders",
      company_id=company,
      user_id=user.id,
      customer_id=customer,
      order_number="KO-1",
      order_date=date(2026, 6, 1),
      status="draft",
      source_invoice_id=ordered_quote,
    )

    data = (await client.get(f"/invoices/{quote}/related")).json()["data"]
    [row] = data["quote_invoices"]
    assert (row["id"], row["invoice_number"], row["status"]) == (str(invoiced), "F1", "draft")
    assert isinstance(row["subtotal"], int | float)
    assert data["quote_order"] is None
    ordered = (await client.get(f"/invoices/{ordered_quote}/related")).json()["data"]
    assert ordered["quote_order"] == {"id": str(order), "order_number": "KO-1"}
    assert ordered["quote_invoices"] == []

    source = (await client.get(f"/invoices/{invoiced}/related")).json()["data"]
    assert source["converted_from"] == {"id": str(quote), "invoice_number": "O1", "document_type": "quote"}
    assert source["quote_invoices"] == []

  async def test_returns_404_for_another_companys_invoice(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    invoice = await insert_invoice(session, other, user.id, status="sent", invoice_number="F1")
    assert (await client.get(f"/invoices/{invoice}/related")).status_code == 404


class TestAsTheInvoicer:
  async def test_opens_the_invoice_and_its_credit_note_but_no_payment_reminder_or_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    entry = await insert_draft_entry(session, company, user.id, source_id=invoice)
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :id"), {"e": entry, "id": invoice})
    note = await insert_invoice(session, company, user.id, status="sent", invoice_number="K1", credited_invoice_id=invoice)
    row = {"invoice_id": invoice, "user_id": user.id, "company_id": company}
    await _insert(session, "invoice_payments", **row, payment_date=date(2026, 6, 20), amount=Decimal(500), journal_entry_id=entry)
    await _insert(session, "invoice_reminders", **row, reminder_level=1, email_to="kund@example.se", sent_at=date(2026, 6, 1))
    request = await _insert(
      session, "rot_rut_payout_requests", company_id=company, user_id=user.id, deduction_type="rot", name="R", requested_total=Decimal(1), file_name="r.xml"
    )
    await _insert(session, "rot_rut_payout_request_items", request_id=request, invoice_id=invoice, requested_amount=Decimal(1))

    async def vouchers(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
      return [{"id": str(entry)}]

    monkeypatch.setattr(detail_reads, "fetch_invoice_payment_vouchers", vouchers)
    closed = ("reminders", "payments", "rot-rut-payout-items", "payment-vouchers")
    for path in closed:
      assert len((await client.get(f"/invoices/{invoice}/{path}")).json()["data"]) == 1
    owner = (await client.get(f"/invoices/{invoice}/related")).json()["data"]
    assert owner["registration_voucher"] is not None

    await set_role(session, company, user.id, "invoicer")

    data = (await client.get(f"/invoices/{invoice}")).json()["data"]
    assert (data["id"], data["customer"]["name"]) == (str(invoice), "Test AB")
    for path in closed:
      response = await client.get(f"/invoices/{invoice}/{path}")
      assert (response.status_code, response.json()) == (200, {"data": []})
    related = (await client.get(f"/invoices/{invoice}/related")).json()["data"]
    assert related == {**owner, "registration_voucher": None}
    assert related["credit_note"]["id"] == str(note)
    assert (await client.get(f"/invoices/{note}/booked-ore")).status_code == 403
