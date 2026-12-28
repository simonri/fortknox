"""Port of src/app/api/invoices/__tests__/route.test.ts (37, 40 with the it.each rows): GET and POST /invoices.

The TS queued each Supabase answer; here the invoices, customers and journal entries are inserted and the shared
builder, the payee resolution and the numbering RPCs run for real (the VAT-rule mocks returned the real rules for a
Swedish customer). A queued `{ error }` is a statement the database refuses (`refuse`), and the GET's database error is
a sales_order_id the uuid cast refuses. A count of `from()` calls is asserted as the rows the route wrote.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.dates import today_iso_stockholm
from api.events.bus import event_bus
from api.invoices import collection_endpoints
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import encrypt_personnummer, insert_customer, insert_invoice, invoice_row, refuse, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_UUID = UUID("550e8400-e29b-41d4-a716-446655440000")
VALID_UUID_2 = UUID("550e8400-e29b-41d4-a716-446655440001")


def spy_emits(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  emitted: list[Any] = []
  real = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    emitted.append(evt)
    return await real(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return emitted


def invoice_body(**overrides: Any) -> dict[str, Any]:
  return {
    "customer_id": str(VALID_UUID),
    "invoice_date": "2024-06-15",
    "due_date": "2024-07-15",
    "currency": "SEK",
    "items": [{"description": "Consulting", "quantity": 10, "unit": "tim", "unit_price": 1000}],
    **overrides,
  }


async def customer(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  return await insert_customer(session, company, user.id, "Test AB", **{"id": VALID_UUID, "customer_type": "swedish_business", **columns})


async def ready(session: AsyncSession, company: UUID, user: User, **customer_columns: Any) -> None:
  """The customer and the company_settings row (momsregistrerad, F-series at 1) a create needs."""
  await customer(session, company, user, **customer_columns)
  await upsert_settings(session, company, user.id, vat_registered=True, invoice_prefix="2026", next_invoice_number=1, next_quote_number=1)


async def invoices_of(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM invoices WHERE company_id = :c ORDER BY created_at"), {"c": company})).mappings()]


async def items_of(session: AsyncSession, invoice_id: Any) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :id ORDER BY sort_order"), {"id": invoice_id})
  return [dict(r) for r in rows.mappings()]


# ── GET /api/invoices ────────────────────────────────────────────────────────────────────────────────────────────


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    res = await anonymous(app, "GET", "/invoices")
    assert res.status_code == 401

  async def test_returns_invoices_list(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    a = await insert_invoice(session, company, user.id, invoice_date=date(2026, 5, 2))
    b = await insert_invoice(session, company, user.id, invoice_date=date(2026, 5, 1))
    res = await client.get("/invoices")
    assert res.status_code == 200
    assert [row["id"] for row in res.json()["data"]] == [str(a), str(b)]
    assert res.json()["count"] == 2

  async def test_masks_the_embedded_customer_personnummer_in_the_list(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The stored ciphertext (the TS used a legacy plaintext value; the CHECK now refuses one).
    customer_id = await insert_customer(session, company, user.id, "Test", personal_number=encrypt_personnummer("19900101-1234"))
    await insert_invoice(session, company, user.id, customer_id=customer_id)
    res = await client.get("/invoices")
    assert res.status_code == 200
    assert res.json()["data"][0]["customer"]["personal_number"] == "********-1234"
    assert "19900101-1234" not in res.text
    # Masking must not strip the rest of the embed.
    assert res.json()["data"][0]["customer"]["name"] == "Test"

  async def test_leaves_an_invoice_without_an_embedded_customer_untouched(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_invoice(session, company, user.id, customer_id=None)
    res = await client.get("/invoices")
    assert res.status_code == 200
    assert res.json()["data"][0]["customer"] is None

  async def test_reports_invoice_register_coverage_alongside_the_list(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The earliest register invoice, and a posted AR verifikat predating it (invoice history living only as journal
    # entries).
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F-1", invoice_date=date(2026, 7, 19), document_type="invoice")
    period_id = await insert_fiscal_period(session, user.id, company)
    await insert_posted_journal_entry(
      session,
      Seeded(user.id, company, period_id),
      voucher_number=1,
      entry_date=date(2026, 3, 1),
      lines=(Line("1510", debit_amount=1000), Line("3001", credit_amount=1000)),
    )
    res = await client.get("/invoices")
    assert res.status_code == 200
    assert res.json()["invoice_register_coverage"] == {"covers_from": "2026-07-19", "has_pre_register_invoices": True}

  async def test_degrades_to_no_coverage_instead_of_failing_the_list(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def failed(*_a: Any, **_k: Any) -> Any:
      raise RuntimeError("statement timeout")

    monkeypatch.setattr(collection_endpoints, "fetch_invoice_register_coverage", failed)
    await insert_invoice(session, company, user.id)
    res = await client.get("/invoices")
    assert res.status_code == 200
    assert res.json()["invoice_register_coverage"] == {"covers_from": None, "has_pre_register_invoices": False}

  async def test_applies_status_filter(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    sent = await insert_invoice(session, company, user.id, status="sent", invoice_number="F-1")
    await insert_invoice(session, company, user.id)
    res = await client.get("/invoices", params={"status": "sent"})
    assert res.status_code == 200
    assert [row["id"] for row in res.json()["data"]] == [str(sent)]
    assert res.json()["count"] == 1

  async def test_applies_pagination(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    ids = [await insert_invoice(session, company, user.id, invoice_date=date(2026, 1, day)) for day in range(30, 0, -1)]
    res = await client.get("/invoices", params={"limit": "10", "offset": "20"})
    assert res.status_code == 200
    assert [row["id"] for row in res.json()["data"]] == [str(i) for i in ids[20:30]]
    assert res.json()["count"] == 30

  async def test_returns_500_on_database_error(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/invoices", params={"sales_order_id": "-" * 36})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"


# ── POST /api/invoices (create invoice) ──────────────────────────────────────────────────────────────────────────


class TestCreateInvoice:
  async def test_returns_400_when_the_chosen_payee_account_is_not_usable_for_the_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await ready(session, company, user)
    res = await client.post("/invoices", json=invoice_body(payment_cash_account_id=str(VALID_UUID_2)))
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAYEE_ACCOUNT_INVALID"
    assert await invoices_of(session, company) == []

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    res = await anonymous(app, "POST", "/invoices", json={"customer_id": str(VALID_UUID), "items": []})
    assert res.status_code == 401

  async def test_returns_404_when_customer_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices", json=invoice_body(customer_id=str(VALID_UUID_2)))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_NOT_FOUND"

  async def test_creates_invoice_with_items_and_emits_event(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)
    emitted = spy_emits(monkeypatch)
    res = await client.post("/invoices", json=invoice_body())
    assert res.status_code == 200
    body = res.json()
    assert body["data"]["invoice_number"] == "2026001"
    # A domestic customer has nothing to explain: no warnings key at all.
    assert "warnings" not in body
    assert [e.type for e in emitted if e.type == "invoice.created"] == ["invoice.created"]
    (row,) = await invoices_of(session, company)
    assert (float(row["subtotal"]), float(row["vat_amount"]), float(row["total"])) == (10000, 2500, 12500)
    assert [(i["description"], float(i["line_total"])) for i in await items_of(session, row["id"])] == [("Consulting", 10000)]

  async def test_creates_the_invoice_with_25_for_an_eu_business_without_a_validated_vat_number_and_says_why_2749(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await ready(session, company, user, customer_type="eu_business", vat_number="DE123456789", vat_number_validated=False, country="DE")
    res = await client.post("/invoices", json=invoice_body())
    # The rule is unchanged (the draft exists, with Swedish VAT); the caller is told which reverse-charge condition
    # failed, and how to fix it.
    assert res.status_code == 200
    body = res.json()
    assert body["data"]
    assert len(body["warnings"]) == 1
    assert body["warnings"][0]["code"] == "EU_BUSINESS_VAT_NUMBER_NOT_VALIDATED"
    assert body["warnings"][0]["message_sv"].startswith("Omvänd skattskyldighet tillämpas inte: momsnumret är inte validerat")
    assert body["warnings"][0]["remediation"]["tool"] == "gnubok_update_customer"

  async def test_saves_an_unnumbered_draft_without_a_number_or_event_when_save_as_draft_is_true(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)
    emitted = spy_emits(monkeypatch)
    res = await client.post("/invoices", json=invoice_body(save_as_draft=True))
    assert res.status_code == 200
    assert res.json()["data"]["invoice_number"] is None
    assert [e for e in emitted if e.type == "invoice.created"] == []
    assert (await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one() == 1

  async def test_rolls_back_invoice_when_items_insertion_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await ready(session, company, user)
    async with refuse(session, "invoice_items", "INSERT", "Items insert failed"):
      res = await client.post("/invoices", json=invoice_body())
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_CREATE_ITEMS_FAILED"
    assert await invoices_of(session, company) == []

  async def test_soft_cancels_the_invoice_when_invoice_number_allocation_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await ready(session, company, user)
    async with refuse(session, "company_settings", "UPDATE", "sequence locked"):
      res = await client.post("/invoices", json=invoice_body())
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_CREATE_NUMBER_ASSIGN_FAILED"
    (row,) = await invoices_of(session, company)
    assert (row["status"], row["invoice_number"]) == ("cancelled", None)

  async def test_removes_the_unnumbered_row_when_the_series_already_has_a_higher_number_nothing_was_used_up(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await ready(session, company, user)
    await upsert_settings(session, company, user.id, invoice_prefix=None, next_invoice_number=1)
    earlier = await insert_invoice(session, company, user.id, status="sent", invoice_number="114647")
    res = await client.post("/invoices", json=invoice_body())
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (409, "INVOICE_NUMBER_SERIES_BEHIND")
    assert "114648 eller högre" in error["message"]
    assert error["details"] == {"prefix": "", "highest_number": 114647, "first_allowed": 114648}
    # Never a soft-cancelled leftover: the row had no number to keep.
    assert [row["id"] for row in await invoices_of(session, company)] == [earlier]
    next_number = await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})
    assert next_number.scalar_one() == 1


# Leveransadress from the invoice editor (crm#1547): the form sends every part as a string, '' for one left empty.
EDITOR_DELIVERY_ADDRESS = {
  "name": " Exempelbutiken Centrum ",
  "address_line1": "Provgatan 12",
  "address_line2": "",
  "postal_code": "111 22",
  "city": "Exempelstad",
  "country": "NO",
}


class TestDeliveryAddress:
  async def test_stores_the_delivery_address_the_editor_sends_trimmed_and_with_empty_parts_unset(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await ready(session, company, user)
    res = await client.post("/invoices", json=invoice_body(delivery_address=EDITOR_DELIVERY_ADDRESS))
    assert res.status_code == 200
    (row,) = await invoices_of(session, company)
    assert row["delivery_address"] == {**EDITOR_DELIVERY_ADDRESS, "name": "Exempelbutiken Centrum", "address_line2": None}

  async def test_stores_no_delivery_address_when_the_editor_sends_the_fields_empty(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await ready(session, company, user)
    res = await client.post("/invoices", json=invoice_body(delivery_address=dict.fromkeys(EDITOR_DELIVERY_ADDRESS, "")))
    assert res.status_code == 200
    (row,) = await invoices_of(session, company)
    assert row["delivery_address"] is None

  @pytest.mark.parametrize(
    "bad",
    [
      pytest.param({"country": "Norge"}, id="a country that is not an ISO code"),
      pytest.param({"street": "Provgatan 12"}, id="an unknown part"),
      pytest.param({"postal_code": "1" * 21}, id="a postal code longer than 20 characters"),
    ],
  )
  async def test_returns_400_for_a_bad_delivery_address_before_reading_anything(self, client: httpx.AsyncClient, company: UUID, bad: dict[str, str]) -> None:
    # No customer exists: a read would have answered 404.
    res = await client.post("/invoices", json=invoice_body(delivery_address={**EDITOR_DELIVERY_ADDRESS, **bad}))
    assert res.status_code == 400
    assert any(e["field"].startswith("delivery_address") for e in res.json()["errors"])


class TestDeliveryNoteNumbering:
  """accounted#33: the delivery-note branch ignored the RPC error and inserted a note with a null number."""

  def body(self) -> dict[str, Any]:
    return invoice_body(document_type="delivery_note", items=[{"description": "Leverans", "quantity": 2, "unit": "st", "unit_price": 500}])

  async def test_numbers_the_note_from_the_fs_series_at_insert(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await ready(session, company, user)
    await upsert_settings(session, company, user.id, next_delivery_note_number=7)
    res = await client.post("/invoices", json=self.body())
    assert res.status_code == 200
    (row,) = await invoices_of(session, company)
    assert (row["invoice_number"], row["document_type"]) == (f"FS-{today_iso_stockholm()[:4]}007", "delivery_note")

  async def test_returns_500_and_inserts_nothing_when_the_number_cannot_be_allocated(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)

    async def refused(*_: Any) -> str:
      raise RpcError("Company settings not found", "P0001")

    monkeypatch.setattr(collection_endpoints, "generate_delivery_note_number", refused)
    res = await client.post("/invoices", json=self.body())
    assert (res.status_code, res.json()["error"]["code"]) == (500, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED")
    assert await invoices_of(session, company) == []


# ── POST /api/invoices (create credit note) ──────────────────────────────────────────────────────────────────────


async def original(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  return await insert_invoice(session, company, user.id, **{"id": VALID_UUID, "status": "sent", "invoice_number": "F-2024001", **columns})


async def insert_item(session: AsyncSession, invoice_id: UUID, **columns: Any) -> None:
  values = {
    "id": uuid4(),
    "invoice_id": invoice_id,
    "sort_order": 0,
    "description": "Consulting",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    **columns,
  }
  await session.execute(text(f"INSERT INTO invoice_items ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)


def credit(client: httpx.AsyncClient) -> Any:
  return client.post("/invoices", json={"credited_invoice_id": str(VALID_UUID)})


class TestCreateCreditNote:
  async def test_returns_404_when_original_invoice_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices", json={"credited_invoice_id": str(VALID_UUID_2)})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_CREDIT_ORIGINAL_NOT_FOUND"

  @pytest.mark.parametrize(
    ("status", "code"),
    [("credited", "INVOICE_CREDIT_ALREADY_CREDITED"), ("draft", "INVOICE_CREDIT_NOT_SENT"), ("cancelled", "INVOICE_CREDIT_NOT_SENT")],
    ids=["already_credited", "draft", "cancelled"],
  )
  async def test_returns_400_for_an_original_that_cannot_be_credited(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, status: str, code: str
  ) -> None:
    await original(session, company, user, status=status)
    res = await credit(client)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == code
    assert ("details" in res.json()["error"]) is (code == "INVOICE_CREDIT_NOT_SENT")

  @pytest.mark.parametrize(
    "columns",
    [
      # document_type 'invoice' too: crediting it would post a second reversal of the same sale.
      pytest.param({"credited_invoice_id": VALID_UUID_2}, id="a credit note"),
      # accounted#58: imported at a system change, often without a link and with status 'paid'.
      pytest.param({"status": "paid", "subtotal": -1000, "vat_amount": -250, "total": -1250}, id="an imported credit note with no link to its original"),
    ],
  )
  async def test_returns_400_invoice_credit_not_invoice_for(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, columns: dict[str, Any]
  ) -> None:
    await insert_invoice(session, company, user.id, id=VALID_UUID_2, status="credited", invoice_number="F-2024000")
    await original(session, company, user, **columns)
    res = await credit(client)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "INVOICE_CREDIT_NOT_INVOICE")

  async def test_refuses_a_partially_paid_invoice_known_gap_needs_issue_credit_note_too(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Documents a KNOWN GAP, not a rule (see the guard): lifting it must fail here and force the coordinated change.
    await original(session, company, user, status="partially_paid", paid_amount=1000, remaining_amount=11500)
    res = await credit(client)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CREDIT_NOT_SENT"

  async def test_creates_a_credit_note_draft_without_booking_or_crediting_the_original(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await original(session, company, user)
    await insert_item(session, VALID_UUID)
    emitted = spy_emits(monkeypatch)
    res = await credit(client)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["status"] == "draft"
    assert data["invoice_number"] == "KR-F-2024001"
    assert data["creation_complete"] is True
    assert (float(data["subtotal"]), float(data["vat_amount"]), float(data["total"])) == (-10000, -2500, -12500)
    assert [(float(i["line_total"]), float(i["vat_amount"])) for i in data["items"]] == [(-10000, -2500)]
    assert emitted == []
    assert (await invoice_row(session, VALID_UUID))["status"] == "sent"
    assert data["journal_entry_id"] is None

  async def test_keeps_deduction_fields_positive_when_crediting_a_rot_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await original(session, company, user, subtotal=60000, vat_amount=15000, total=75000, deduction_total=22500)
    await insert_item(
      session,
      VALID_UUID,
      description="Snickeri",
      quantity=30,
      unit_price=2000,
      line_total=60000,
      vat_amount=15000,
      deduction_type="rot",
      deduction_amount=22500,
      labor_hours=30,
    )
    res = await credit(client)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (float(data["total"]), float(data["subtotal"]), float(data["vat_amount"]), float(data["deduction_total"])) == (-75000, -60000, -15000, 22500)
    (item,) = data["items"]
    assert (float(item["line_total"]), float(item["vat_amount"]), item["deduction_type"], float(item["deduction_amount"])) == (-60000, -15000, "rot", 22500)

  async def test_numbers_the_credit_note_from_the_external_number_for_a_self_billed_original(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await original(session, company, user, invoice_number=None, external_invoice_number="SB-2026-17", is_self_billed=True)
    await insert_item(session, VALID_UUID, description="Provision", quantity=1, unit="st", unit_price=10000)
    res = await credit(client)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["invoice_number"], data["notes"]) == ("KR-SB-2026-17", "Krediterar faktura SB-2026-17")
    assert "null" not in data["invoice_number"]
    assert "null" not in data["notes"]

  async def test_returns_a_typed_400_when_the_original_carries_no_number_at_all(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Both numbers null cannot happen for an issued invoice: invoices_sent_requires_number refuses the row, so the
    # test lifts it inside its own (rolled-back) transaction to reach the defensive path.
    await session.execute(text("ALTER TABLE invoices DROP CONSTRAINT invoices_sent_requires_number"))
    await original(session, company, user, invoice_number=None)
    res = await credit(client)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CREDIT_NO_NUMBER"
    assert "details" not in res.json()["error"]

  async def test_returns_an_existing_credit_note_draft_instead_of_creating_a_duplicate(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await original(session, company, user)
    existing = await insert_invoice(
      session, company, user.id, invoice_number="KR-F-2024001", credited_invoice_id=VALID_UUID, subtotal=-10000, total=-12500, vat_amount=-2500
    )
    res = await credit(client)
    assert res.status_code == 200
    assert res.json()["data"]["id"] == str(existing)
    assert len(await invoices_of(session, company)) == 2

  async def test_reopens_a_cancelled_credit_note_draft_that_was_never_booked_with_its_number_and_the_originals_rounding(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await original(session, company, user, ore_rounding=True)
    existing = await insert_invoice(session, company, user.id, status="cancelled", invoice_number="KR-F-2024001", credited_invoice_id=VALID_UUID, total=-12500)
    res = await client.post("/invoices", json={"credited_invoice_id": str(VALID_UUID), "reason": "Fel belopp"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["id"], data["status"], data["invoice_number"], data["notes"]) == (str(existing), "draft", "KR-F-2024001", "Fel belopp")
    assert data["ore_rounding"] is True
    assert data["invoice_date"] == data["due_date"] == today_iso_stockholm()

  async def test_never_reopens_a_credit_note_whose_credit_was_undone(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await original(session, company, user)
    existing = await insert_invoice(session, company, user.id, status="cancelled", invoice_number="KR-F-2024001", credited_invoice_id=VALID_UUID, total=-12500)
    await session.execute(text("UPDATE invoices SET credit_undone_at = now() WHERE id = :id"), {"id": existing})
    res = await credit(client)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INVOICE_CREDIT_UNDONE_BEFORE")
    assert (await invoice_row(session, existing))["status"] == "cancelled"

  async def test_rolls_back_credit_note_when_items_insertion_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await original(session, company, user)
    await insert_item(session, VALID_UUID, quantity=1, unit="st", unit_price=1000, line_total=1000, vat_amount=250)
    async with refuse(session, "invoice_items", "INSERT", "Items insert failed"):
      res = await credit(client)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_CREATE_ITEMS_FAILED"
    assert [row["id"] for row in await invoices_of(session, company)] == [VALID_UUID]

  async def test_numbers_a_quote_from_the_of_series_at_insert_and_never_touches_the_f_series_or_the_event_bus(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await ready(session, company, user)
    emitted = spy_emits(monkeypatch)
    res = await client.post("/invoices", json=invoice_body(valid_until="2024-07-15", document_type="quote"))
    assert res.status_code == 200
    assert res.json()["data"]["invoice_number"] == "OF-001"
    counters = (await session.execute(text("SELECT next_quote_number, next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})).one()
    assert tuple(counters) == (2, 1)
    (row,) = await invoices_of(session, company)
    assert (row["invoice_number"], row["document_type"], row["valid_until"]) == ("OF-001", "quote", date(2024, 7, 15))
    # The decision column is set by the DB trigger, never by a writer.
    assert row["quote_status"] == "open"
    assert float(row["remaining_amount"]) == 0
    assert [e for e in emitted if e.type == "invoice.created"] == []

  async def test_rejects_a_quote_without_valid_until(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(
      "/invoices", json=invoice_body(document_type="quote", items=[{"description": "Consulting", "quantity": 1, "unit": "st", "unit_price": 100}])
    )
    assert res.status_code == 400
    assert "valid_until" in [e["field"] for e in res.json()["errors"]]
