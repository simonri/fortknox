"""Port of convert-route.test.ts (src/extensions/general/invoice-inbox/__tests__, 30 cases at f55bc8614): POST /items/:id/convert,
the exchange rate and SEK amounts on convert, DELETE /items/:id, defer_invoice_booking, GET /items/:id/credit-target and
the non-VAT-registered company.

The TS mocked createSupplierInvoiceRegistrationEntry (the verifikat) and Riksbanken's fetchExchangeRate; the same two
seams are monkeypatched here, and the item, supplier, settings and pool rows the TS queued are rows the case inserts.
What the TS read off a captured insert payload is read off the stored row. The 401 cases (a route called without a
context) are Python-only: the TS removed them, its typed handlers always have one.

The conversion is still src/lib/operations/inbox-convert.ts at b0b481b9d (api.documents.inbox_convert). What the head
adds to it (the pair guard, who holds a duplicate number, the suggestion log) is _HEAD_CONVERT's: expected to fail
(strict) until agent.api.20 ports the head conversion, then required to pass.
"""

import csv
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.bookkeeping.rows import pg_row
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_registration_entry_input
from api.currency import riksbanken
from api.models.user import User
from api.supplier_invoices import inbox_item_routes
from api.tests.banking.conftest import insert_document, insert_inbox_item, replica
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.port_manifest import CLOSED, MANIFEST
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def _chunk_open(chunk: str) -> bool:
  with (MANIFEST / "chunks.csv").open() as f:
    return any(r["chunk"] == chunk and r["status"] not in CLOSED for r in csv.DictReader(f))


_HEAD_CONVERT = pytest.mark.xfail(
  condition=_chunk_open("agent.api.20"), reason="api.documents.inbox_convert is at b0b481b9d until agent.api.20 ports the head convert", strict=True
)

VALID_CONVERT_BODY: dict[str, Any] = {
  "supplier_invoice_number": "F-2024-001",
  "invoice_date": "2024-06-15",
  "due_date": "2024-07-15",
  "items": [{"description": "Konsulttjänster", "amount": 10000, "account_number": "6200", "vat_rate": 0.25}],
}


class Registration:
  """createSupplierInvoiceRegistrationEntry: resolves `{ id: 'je-1' }` and records its arguments."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.entry_id = str(uuid4())
    self.calls: list[tuple[Any, ...]] = []

    async def create(_session: Any, company_id: Any, user_id: Any, invoice: Any, items: Any, supplier_type: Any, supplier_name: Any = None) -> Any:
      self.calls.append((company_id, user_id, dict(invoice), [dict(i) for i in items], supplier_type))
      return {"id": self.entry_id}

    monkeypatch.setattr(bookkeeping, "create_supplier_invoice_registration_entry", create)


class Rates:
  """fetchExchangeRate as a vi.fn(): None unless a case sets a rate."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.result: dict[str, Any] | None = None
    self.calls: list[tuple[Any, ...]] = []

    async def fetch(currency: Any, day: Any = None, session: Any = None) -> Any:
      self.calls.append((currency, day, session))
      return self.result

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)


@pytest.fixture
def registration(monkeypatch: pytest.MonkeyPatch) -> Registration:
  return Registration(monkeypatch)


@pytest.fixture
def rates(monkeypatch: pytest.MonkeyPatch) -> Rates:
  return Rates(monkeypatch)


async def settings(session: AsyncSession, company: UUID, user: User, **columns: Any) -> None:
  values = {"accounting_method": "cash", "defer_invoice_booking": False, "vat_registered": True, **columns}
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"""
      INSERT INTO company_settings (company_id, user_id, {", ".join(values)}) VALUES (:c, :u, {", ".join(f":{k}" for k in values)})
      ON CONFLICT (company_id) DO UPDATE SET {sets}
    """),
    {"c": company, "u": user.id, **values},
  )


async def supplier(session: AsyncSession, company: UUID, user: User, name: str = "Konsult AB") -> str:
  return str(
    (
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name, supplier_type) VALUES (:c, :u, :n, 'swedish_business') RETURNING id"),
        {"c": company, "u": user.id, "n": name},
      )
    ).scalar_one()
  )


async def item(session: AsyncSession, company: UUID, user: User, *, extracted_data: Any = None, channel_context: Any = None, **columns: Any) -> str:
  item_id = str(await insert_inbox_item(session, company, user.id, **columns))
  for column, value in (("extracted_data", extracted_data), ("channel_context", channel_context)):
    if value is not None:
      await session.execute(text(f"UPDATE invoice_inbox_items SET {column} = CAST(:v AS jsonb) WHERE id = :id"), {"v": json.dumps(value), "id": item_id})
  return item_id


async def convert(session: AsyncSession, company: UUID, user: User, item_id: str, body: Any) -> tuple[Any, Any]:
  ctx, _, emit = make_ctx(session, company, user.id)
  response = await route("POST", "/items/:id/convert")(make_request("POST", f"/items/{item_id}/convert", body, query={"_id": item_id}), ctx)
  return response, emit


async def invoice_row(session: AsyncSession, company: UUID) -> dict[str, Any] | None:
  row = (
    (await session.execute(text("SELECT * FROM supplier_invoices WHERE company_id = :c ORDER BY created_at DESC LIMIT 1"), {"c": company})).mappings().first()
  )
  return dict(row) if row is not None else None


async def item_rows(session: AsyncSession, invoice_id: Any) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM supplier_invoice_items WHERE supplier_invoice_id = :id ORDER BY sort_order"), {"id": invoice_id})
  return [dict(r) for r in rows.mappings()]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  """A cash-method company with a supplier, and the body naming it."""
  await settings(session, company, user)
  supplier_id = await supplier(session, company, user)
  return {"supplier_id": supplier_id, "body": {**VALID_CONVERT_BODY, "supplier_id": supplier_id}}


class TestConvert:
  async def test_returns_401_when_no_context(self) -> None:
    response = await route("POST", "/items/:id/convert")(make_request("POST", "/items/i/convert", VALID_CONVERT_BODY, query={"_id": "i"}), None)
    assert response.status_code == 401

  async def test_returns_404_when_item_not_found(self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]) -> None:
    response, _ = await convert(session, company, user, str(uuid4()), world["body"])
    assert response.status_code == 404

  async def test_returns_409_when_item_already_linked_to_a_supplier_invoice(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    async with replica(session):
      item_id = await item(session, company, user, created_supplier_invoice_id=uuid4())
    response, _ = await convert(session, company, user, item_id, world["body"])
    assert response.status_code == 409

  @_HEAD_CONVERT
  async def test_refuses_an_invoice_whose_receipt_is_booked_already_naming_that_verifikat_before_anything_is_written(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    message = "Kvittot från samma köp är redan bokfört på verifikat A66. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger."

    async def refuse(*_: Any, **__: Any) -> OperationOutcome:
      details = {"sibling_item_id": "item-receipt", "sibling_kind": "receipt", "journal_entry_id": "je-66", "voucher": "A66", "supplier_invoice_id": None}
      return OperationOutcome(ok=False, code="INBOX_ITEM_PAIR_ALREADY_BOOKED", details=details, message_sv=message, message_en="x")

    monkeypatch.setattr(agent, "refuse_when_pair_booked", refuse, raising=False)
    response, _ = await convert(session, company, user, await item(session, company, user), world["body"])
    assert response.status_code == 409
    error = body_of(response)["error"]
    assert error["code"] == "INBOX_ITEM_PAIR_ALREADY_BOOKED"
    assert "A66" in error["message"]
    assert await invoice_row(session, company) is None

  async def test_refuses_a_credit_note_with_409_and_the_invoice_it_credits(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    supplier_id = world["supplier_id"]
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, total)
        VALUES (:c, :u, :s, 3, 'F-2024-001', DATE '2024-06-15', DATE '2024-07-15', 'approved', 'SEK', 12500)
      """),
      {"c": company, "u": user.id, "s": supplier_id},
    )
    target = (await invoice_row(session, company) or {})["id"]
    item_id = await item(
      session,
      company,
      user,
      matched_supplier_id=supplier_id,
      extracted_data={
        "documentKind": "credit_note",
        "supplier": {"name": "Konsult AB"},
        "invoice": {"invoiceNumber": "K-1", "invoiceDate": "2024-06-20", "currency": "SEK", "creditedInvoiceNumber": "F-2024-001"},
        "totals": {"subtotal": -10000, "vatAmount": -2500, "total": -12500},
        "lineItems": [],
      },
    )
    response, _ = await convert(session, company, user, item_id, world["body"])
    assert response.status_code == 409
    error = body_of(response)["error"]
    assert error["code"] == "INBOX_ITEM_IS_CREDIT_NOTE"
    assert error["details"]["credit_target"]["status"] == "matched"
    assert error["details"]["credit_target"]["invoice"]["supplier_invoice_id"] == str(target)
    assert (await session.execute(text("SELECT count(*) FROM supplier_invoices WHERE company_id = :c"), {"c": company})).scalar_one() == 1

  async def test_returns_400_when_required_fields_missing(self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]) -> None:
    response, _ = await convert(session, company, user, await item(session, company, user), {"items": []})
    assert response.status_code == 400

  async def test_returns_404_when_supplier_not_found_in_company(self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]) -> None:
    response, _ = await convert(session, company, user, await item(session, company, user), {**world["body"], "supplier_id": str(uuid4())})
    assert response.status_code == 404

  async def test_returns_409_not_500_when_the_supplier_invoice_number_already_exists(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], registration: Registration
  ) -> None:
    await settings(session, company, user, accounting_method="accrual")
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status)
        VALUES (:c, :u, :s, 1, 'F-2024-001', DATE '2024-06-15', DATE '2024-07-15', 'approved')
      """),
      {"c": company, "u": user.id, "s": world["supplier_id"]},
    )
    existing = (await invoice_row(session, company) or {})["id"]
    response, _ = await convert(session, company, user, await item(session, company, user), world["body"])
    assert response.status_code == 409
    error = body_of(response)["error"]
    assert error["code"] == "SI_CREATE_DUPLICATE_INVOICE_NUMBER"
    assert error["details"]["existing"]["id"] == str(existing)
    # Data minimisation: only the server-authoritative `existing` row, never the request body.
    assert "supplierId" not in error["details"]
    assert "supplierInvoiceNumber" not in error["details"]

  @_HEAD_CONVERT
  async def test_names_what_holds_the_duplicate_number_and_the_verifikat_it_is_booked_on(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    """The duplicate case's payload at the head: the holder's payment state and its verifikat."""
    period = await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
    entry_id = await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=71, entry_date=date(2024, 6, 15))
    async with replica(session):
      existing = (
        await session.execute(
          text("""
            INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
                                           paid_at, remaining_amount, registration_journal_entry_id)
            VALUES (:c, :u, :s, 1, 'F-2024-001', DATE '2024-06-15', DATE '2024-07-15', 'paid', TIMESTAMPTZ '2026-10-28T09:12:00Z', 0, :je)
            RETURNING id
          """),
          {"c": company, "u": user.id, "s": world["supplier_id"], "je": entry_id},
        )
      ).scalar_one()
    response, _ = await convert(session, company, user, await item(session, company, user), world["body"])
    assert response.status_code == 409
    holder = body_of(response)["error"]["details"]["existing"]
    assert datetime.fromisoformat(holder.pop("paid_at")) == datetime(2026, 10, 28, 9, 12, tzinfo=UTC)
    assert holder == {
      "id": str(existing),
      "supplier_invoice_number": "F-2024-001",
      "status": "paid",
      "credit_note_id": None,
      "remaining_amount": 0,
      "voucher": {"journal_entry_id": str(entry_id), "label": "A71"},
    }

  @_HEAD_CONVERT
  async def test_takes_the_models_reading_before_the_invoice_is_written_and_records_the_registration_against_it(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The success case's suggestion-log half at the head."""
    written_at_snapshot: list[bool] = []
    recorded: list[tuple[Any, ...]] = []

    async def snapshot(_session: Any, company_id: Any, row: Any) -> dict[str, Any]:
      written_at_snapshot.append(await invoice_row(session, company) is not None)
      return {"companyId": company_id, "inboxItemId": row["id"], "documentId": row["document_id"], "extraction": None, "model": None}

    async def record(*args: Any) -> None:
      recorded.append(args[1:])

    monkeypatch.setattr(agent, "snapshot_inbox_extraction", snapshot)
    monkeypatch.setattr(agent, "record_inbox_decision", record)
    document = await insert_document(session, company, user.id)
    item_id = await item(session, company, user, document_id=document)
    response, _ = await convert(session, company, user, item_id, world["body"])
    assert response.status_code == 200
    assert written_at_snapshot == [False]
    ((taken, booking, user_id, checks),) = recorded
    assert (str(taken["inboxItemId"]), str(taken["documentId"])) == (item_id, str(document))
    assert str(booking["supplier_invoice_id"]) == body_of(response)["data"]["id"]
    assert (booking["fields"]["invoice_number"], booking["fields"]["invoice_date"]) == ("F-2024-001", world["body"]["invoice_date"])
    assert str(user_id) == str(user.id)
    assert [dict(c) for c in checks] == [{"id": "already_booked", "result": "pass", "detail": None}, {"id": "payee_alert", "result": "pass", "detail": None}]

  async def test_successfully_converts_inbox_item_to_supplier_invoice(self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]) -> None:
    item_id = await item(session, company, user, document_id=await insert_document(session, company, user.id))
    response, _ = await convert(session, company, user, item_id, world["body"])
    assert response.status_code == 200
    data = body_of(response)["data"]
    created = await invoice_row(session, company)
    assert created is not None
    assert data["id"] == str(created["id"])
    assert data["inbox_item_id"] == item_id
    assert str((await fetch_row(session, "invoice_inbox_items", item_id))["created_supplier_invoice_id"]) == str(created["id"])

  async def test_passes_the_conversions_warnings_on(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Python-only: a non-blocking note of the conversion reaches the answer, as code and Swedish message."""
    outcome = SimpleNamespace(
      ok=True,
      dry_run=False,
      data={"invoice": {"id": "si-1"}, "items": []},
      warnings=[{"code": "PAYEE_DETAILS_MISSING", "message_sv": "Bankuppgifter saknas.", "message_en": "Bank details are missing."}],
    )

    async def converted(*_a: Any, **_k: Any) -> Any:
      return outcome

    monkeypatch.setattr(inbox_item_routes, "convert_inbox_item_to_supplier_invoice", converted)
    response, _ = await convert(session, company, user, str(uuid4()), world["body"])
    assert body_of(response)["warnings"] == [{"code": "PAYEE_DETAILS_MISSING", "message": "Bankuppgifter saknas."}]
    outcome.warnings = []
    response, _ = await convert(session, company, user, str(uuid4()), world["body"])
    assert "warnings" not in body_of(response)

  async def test_defaults_the_supplier_invoice_notes_to_the_rendered_whatsapp_channel_context(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    item_id = await item(session, company, user, source="whatsapp", channel_context={"channel": "whatsapp", "user_note": "Serverlicens för Q3"})
    response, _ = await convert(session, company, user, item_id, world["body"])
    assert response.status_code == 200
    assert (await invoice_row(session, company) or {})["notes"] == "Serverlicens för Q3"

  async def test_honors_an_explicitly_cleared_notes_field_on_convert(self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]) -> None:
    item_id = await item(session, company, user, source="whatsapp", channel_context={"channel": "whatsapp", "user_note": "Från chatten"})
    response, _ = await convert(session, company, user, item_id, {**world["body"], "notes": ""})
    assert response.status_code == 200
    assert (await invoice_row(session, company) or {})["notes"] is None

  async def test_never_defaults_an_unreviewed_caption_onto_the_supplier_invoice(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    item_id = await item(session, company, user, source="whatsapp", channel_context={"channel": "whatsapp", "caption": "lunch med Anna, hon bjöd tillbaka"})
    response, _ = await convert(session, company, user, item_id, world["body"])
    assert response.status_code == 200
    assert (await invoice_row(session, company) or {})["notes"] is None

  async def test_keeps_caller_supplied_notes_over_the_channel_context_on_convert(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    item_id = await item(session, company, user, source="whatsapp", channel_context={"channel": "whatsapp", "user_note": "Från chatten"})
    response, _ = await convert(session, company, user, item_id, {**world["body"], "notes": "Egen anteckning"})
    assert response.status_code == 200
    assert (await invoice_row(session, company) or {})["notes"] == "Egen anteckning"

  async def test_emits_supplier_invoice_registered_and_supplier_invoice_confirmed_events(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    _, emit = await convert(session, company, user, await item(session, company, user), world["body"])
    assert [e.type for e in emit.events] == ["supplier_invoice.registered", "supplier_invoice.confirmed"]

  async def test_creates_registration_journal_entry_when_accounting_method_is_accrual(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], registration: Registration
  ) -> None:
    await settings(session, company, user, accounting_method="accrual")
    response, _ = await convert(session, company, user, await item(session, company, user), world["body"])
    assert response.status_code == 200
    assert body_of(response)["data"]["registration_journal_entry_id"] == registration.entry_id
    assert len(registration.calls) == 1

  async def test_carries_default_dimensions_onto_the_invoice_and_each_lines_bag_onto_its_item_and_the_registration_verifikat(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], registration: Registration
  ) -> None:
    await settings(session, company, user, accounting_method="accrual")
    body = {
      **world["body"],
      "default_dimensions": {"1": "KS01", "6": "P001"},
      "items": [
        {"description": "Konsulttjänster", "amount": 8000, "account_number": "6200", "vat_rate": 0.25, "dimensions": {"6": "P002", "20": "KUND42"}},
        {"description": "Material", "amount": 2000, "account_number": "4010", "vat_rate": 0.25},
      ],
    }
    response, _ = await convert(session, company, user, await item(session, company, user), body)
    assert response.status_code == 200
    created = await invoice_row(session, company) or {}
    assert created["default_dimensions"] == {"1": "KS01", "6": "P001"}
    assert [(r["account_number"], r["dimensions"]) for r in await item_rows(session, created["id"])] == [
      ("6200", {"6": "P002", "20": "KUND42"}),
      ("4010", {}),
    ]
    booked_items = registration.calls[-1][3]
    assert [r["dimensions"] for r in booked_items] == [{"6": "P002", "20": "KUND42"}, {}]

  async def test_refuses_a_malformed_dimensions_bag_with_400_before_anything_is_written(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any]
  ) -> None:
    response, _ = await convert(session, company, user, await item(session, company, user), {**world["body"], "default_dimensions": {"projekt": "P001"}})
    assert response.status_code == 400
    assert await invoice_row(session, company) is None


class TestConvertExchangeRate:
  async def test_populates_total_sek_for_a_sek_invoice_and_never_asks_for_a_rate(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], rates: Rates
  ) -> None:
    response, _ = await convert(session, company, user, await item(session, company, user), world["body"])
    assert response.status_code == 200
    created = await invoice_row(session, company) or {}
    # 10 000 + 25 % = 12 500. total_sek used to stay NULL because the writer gated it on an exchange rate.
    assert (created["subtotal_sek"], created["vat_amount_sek"], created["total_sek"]) == (Decimal(10000), Decimal(2500), Decimal(12500))
    assert created["total_sek"] == created["total"]
    assert (created["exchange_rate"], created["exchange_rate_date"]) == (None, None)
    assert rates.calls == []

  async def test_honours_a_caller_supplied_rate_on_a_foreign_invoice(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], rates: Rates
  ) -> None:
    response, _ = await convert(session, company, user, await item(session, company, user), {**world["body"], "currency": "EUR", "exchange_rate": 11.5})
    assert response.status_code == 200
    created = await invoice_row(session, company) or {}
    assert (created["currency"], created["exchange_rate"], created["total_sek"]) == ("EUR", Decimal("11.5"), Decimal(143750))
    assert rates.calls == []

  async def test_fetches_the_invoice_date_rate_when_the_extracted_invoice_carries_none(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], rates: Rates
  ) -> None:
    rates.result = {"currency": "EUR", "rate": Decimal("11.2"), "date": "2024-06-14"}
    response, _ = await convert(session, company, user, await item(session, company, user), {**world["body"], "currency": "EUR"})
    assert response.status_code == 200
    assert len(rates.calls) == 1
    currency, day, rate_session = rates.calls[0]
    assert (currency, str(day)[:10]) == ("EUR", "2024-06-15")
    # The session must reach fetchExchangeRate or the shared exchange_rates cache is never consulted.
    assert rate_session is session
    created = await invoice_row(session, company) or {}
    assert (created["exchange_rate"], str(created["exchange_rate_date"]), created["total_sek"]) == (Decimal("11.2"), "2024-06-14", Decimal(140000))

  async def test_refuses_the_conversion_with_si_fx_rate_missing_when_no_rate_can_be_resolved(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], rates: Rates
  ) -> None:
    before = (await session.execute(text("SELECT next_arrival_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one_or_none()
    response, _ = await convert(session, company, user, await item(session, company, user), {**world["body"], "currency": "USD"})
    assert response.status_code == 400
    error = body_of(response)["error"]
    assert (error["code"], error["details"]["currency"]) == ("SI_FX_RATE_MISSING", "USD")
    # Nothing written, no ankomstnummer burned: the item stays convertible.
    assert await invoice_row(session, company) is None
    after = (await session.execute(text("SELECT next_arrival_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one_or_none()
    assert after == before


class TestDeleteItem:
  def req(self, item_id: str) -> Any:
    return make_request("DELETE", f"/items/{item_id}", query={"_id": item_id})

  async def test_returns_401_when_no_context(self) -> None:
    assert (await route("DELETE", "/items/:id")(self.req("i"), None)).status_code == 401

  async def test_returns_404_when_item_not_found(self, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await route("DELETE", "/items/:id")(self.req(str(uuid4())), ctx)).status_code == 404

  async def test_returns_409_when_item_is_linked_to_a_supplier_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    async with replica(session):
      item_id = await item(session, company, user, created_supplier_invoice_id=uuid4())
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await route("DELETE", "/items/:id")(self.req(item_id), ctx)).status_code == 409

  async def test_deletes_a_free_standing_inbox_item(self, session: AsyncSession, company: UUID, user: User) -> None:
    item_id = await item(session, company, user)
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("DELETE", "/items/:id")(self.req(item_id), ctx)
    assert response.status_code == 200
    assert body_of(response)["data"]["deleted"] is True
    assert (await session.execute(text("SELECT count(*) FROM invoice_inbox_items WHERE id = :id"), {"id": item_id})).scalar_one() == 0


class TestConvertDefersBooking:
  async def test_registers_without_the_registration_je_when_the_company_defers_booking(
    self, session: AsyncSession, company: UUID, user: User, world: dict[str, Any], registration: Registration
  ) -> None:
    await settings(session, company, user, accounting_method="accrual", defer_invoice_booking=True)
    response, _ = await convert(session, company, user, await item(session, company, user), world["body"])
    assert response.status_code == 200
    assert body_of(response)["data"]["registration_journal_entry_id"] is None
    assert registration.calls == []


class TestCreditTarget:
  def req(self, item_id: str) -> Any:
    return make_request("GET", f"/items/{item_id}/credit-target", query={"_id": item_id})

  async def test_returns_401_without_a_context_and_404_for_an_unknown_item(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await route("GET", "/items/:id/credit-target")(self.req("i"), None)).status_code == 401
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await route("GET", "/items/:id/credit-target")(self.req(str(uuid4())), ctx)).status_code == 404

  async def test_answers_is_credit_note_false_for_a_supplier_invoice_without_looking_for_a_target(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.supplier_invoices import credit_target

    looked: list[Any] = []

    async def resolve(*a: Any, **k: Any) -> Any:
      looked.append(a)
      return None

    monkeypatch.setattr(credit_target, "resolve_inbox_credit_target", resolve)
    item_id = await item(session, company, user, extracted_data={"documentKind": "supplier_invoice", "totals": {"total": 100, "subtotal": 80, "vatAmount": 20}})
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("GET", "/items/:id/credit-target")(self.req(item_id), ctx)
    assert response.status_code == 200
    assert body_of(response)["data"] == {"is_credit_note": False, "credit_target": None}
    assert looked == []

  async def test_names_the_invoice_a_credit_note_credits_and_flags_a_partial_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    supplier_id = await supplier(session, company, user)
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, total)
        VALUES (:c, :u, :s, 3, 'F-2024-001', DATE '2024-06-15', DATE '2024-07-15', 'approved', 'SEK', 12500)
      """),
      {"c": company, "u": user.id, "s": supplier_id},
    )
    item_id = await item(
      session,
      company,
      user,
      matched_supplier_id=supplier_id,
      extracted_data={"documentKind": "credit_note", "invoice": {"currency": "SEK", "creditedInvoiceNumber": "F-2024-001"}, "totals": {"total": -2500}},
    )
    ctx, _, _ = make_ctx(session, company, user.id)
    response = await route("GET", "/items/:id/credit-target")(self.req(item_id), ctx)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert data["is_credit_note"] is True
    assert (data["credit_target"]["status"], data["credit_target"]["credit_total"]) == ("partial", 2500)


class TestConvertNonVatRegistered:
  """A supplier invoice as a caller that does not fold it sends it: 2000 excluding VAT at 25 %."""

  NET_AT_25: dict[str, Any] = {**VALID_CONVERT_BODY, "items": [{"description": "Båtplats", "amount": 2000, "account_number": "5010", "vat_rate": 0.25}]}

  async def convert_as(
    self, session: AsyncSession, company: UUID, user: User, registration: Registration, vat_registered: bool, body: dict[str, Any] | None = None
  ) -> tuple[int, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    await settings(session, company, user, accounting_method="accrual", vat_registered=vat_registered)
    supplier_id = await supplier(session, company, user)
    await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
    response, _ = await convert(session, company, user, await item(session, company, user), {**(body or self.NET_AT_25), "supplier_id": supplier_id})
    invoice = await invoice_row(session, company) or {}
    items = await item_rows(session, invoice["id"])
    # The verifikat the real generator builds from the rows handed to it.
    _, _, booked_invoice, booked_items, supplier_type = registration.calls[0]
    entry = await build_supplier_invoice_registration_entry_input(session, company, {**booked_invoice, **pg_row(invoice)}, booked_items, supplier_type)
    assert entry is not None
    return response.status_code, invoice, items, entry["lines"]

  @staticmethod
  def line(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
    return next((ln for ln in lines if ln["account_number"] == account), None)

  async def test_books_the_seller_vat_as_cost_one_row_of_2500_at_0_a_2500_payable_no_2641(
    self, session: AsyncSession, company: UUID, user: User, registration: Registration
  ) -> None:
    status, invoice, items, lines = await self.convert_as(session, company, user, registration, False)
    assert status == 200
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"], invoice["remaining_amount"], invoice["total_sek"]) == (2500, 0, 2500, 2500, 2500)
    assert len(items) == 1
    assert (items[0]["account_number"], items[0]["quantity"], items[0]["unit_price"], items[0]["line_total"], items[0]["vat_rate"], items[0]["vat_amount"]) == (
      "5010",
      1,
      2500,
      2500,
      0,
      0,
    )
    assert self.line(lines, "2641") is None
    assert (self.line(lines, "5010") or {})["debit_amount"] == 2500
    assert (self.line(lines, "2440") or {})["credit_amount"] == 2500

  async def test_leaves_the_editors_already_folded_request_as_it_is(self, session: AsyncSession, company: UUID, user: User, registration: Registration) -> None:
    folded = {**VALID_CONVERT_BODY, "vat_treatment": "exempt", "items": [{"description": "Båtplats", "amount": 2500, "account_number": "5010", "vat_rate": 0}]}
    _, invoice, items, lines = await self.convert_as(session, company, user, registration, False, folded)
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"]) == (2500, 0, 2500)
    assert (items[0]["line_total"], items[0]["vat_rate"], items[0]["vat_amount"]) == (2500, 0, 0)
    assert (self.line(lines, "2440") or {})["credit_amount"] == 2500

  async def test_leaves_a_vat_registered_company_unchanged_2000_cost_500_on_2641_2500_payable(
    self, session: AsyncSession, company: UUID, user: User, registration: Registration
  ) -> None:
    status, invoice, items, lines = await self.convert_as(session, company, user, registration, True)
    assert status == 200
    assert (invoice["subtotal"], invoice["vat_amount"], invoice["total"], invoice["remaining_amount"]) == (2000, 500, 2500, 2500)
    assert (items[0]["unit_price"], items[0]["line_total"], items[0]["vat_rate"], items[0]["vat_amount"]) == (2000, 2000, Decimal("0.25"), 500)
    assert (self.line(lines, "2641") or {})["debit_amount"] == 500
    assert (self.line(lines, "2440") or {})["credit_amount"] == 2500
