"""Port of src/app/api/invoices/self-billed/__tests__/route.test.ts (10): POST /invoices/self-billed.

The TS mocked the VAT rules, Riksbanken and createInvoiceJournalEntry. Here the rules are the real ones (they agree
with the TS's domestic and EU mocks), the verifikat is the real one through the engine on a real fiscal period, and
the generator is wrapped where a case asserts on its arguments. The one case whose mocked permitted set no real
customer has (domestic without 0 %) patches the set, as the TS did. Riksbanken answers no rate (the TS mock).
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.currency import riksbanken
from api.events.bus import event_bus
from api.invoices import self_billed_sale
from api.invoices.vat_rules import VatRateOption
from api.models.user import User
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_customer, upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_UUID = UUID("550e8400-e29b-41d4-a716-446655440000")
URL = "/invoices/self-billed"
VALID_BODY: dict[str, Any] = {
  "customer_id": str(VALID_UUID),
  "external_invoice_number": "KUND-55012",
  "self_billing_agreement_ref": "Avtal 2026-01",
  "invoice_date": "2026-06-01",
  "received_date": "2026-06-02",
  "due_date": "2026-06-30",
  "currency": "SEK",
  "items": [{"description": "Konsulttjänst", "quantity": 10, "unit": "tim", "unit_price": 1000}],
}


@pytest.fixture(autouse=True)
def no_fx_rate(monkeypatch: pytest.MonkeyPatch) -> None:
  async def none(*_: Any, **__: Any) -> None:
    return None

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", none)


async def seed(
  session: AsyncSession, company: UUID, user: User, *, method: str = "accrual", entity: str = "aktiebolag", period: bool = True, **customer: Any
) -> None:
  await upsert_settings(session, company, user.id, accounting_method=method, entity_type=entity, vat_registered=True)
  if period:
    await insert_fiscal_period(session, user.id, company)
  await insert_customer(session, company, user.id, customer.pop("name", "Test AB"), **{"id": VALID_UUID, "customer_type": "swedish_business", **customer})


def spy_entries(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []
  real = self_billed_sale.create_invoice_journal_entry

  async def wrapped(*args: Any) -> Any:
    calls.append(args)
    return await real(*args)

  monkeypatch.setattr(self_billed_sale, "create_invoice_journal_entry", wrapped)
  return calls


async def invoices_of(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM invoices WHERE company_id = :c"), {"c": company})).mappings()]


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "POST", URL, json=VALID_BODY)).status_code == 401


async def test_returns_400_when_external_invoice_number_is_missing(client: httpx.AsyncClient, company: UUID) -> None:
  body = {k: v for k, v in VALID_BODY.items() if k != "external_invoice_number"}
  res = await client.post(URL, json=body)
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_returns_404_when_the_customer_issuer_is_not_found(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(URL, json=VALID_BODY)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_NOT_FOUND"


async def test_rejects_an_item_vat_rate_the_customer_is_not_allowed_to_use(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Domestic-only set: 0 % is NOT allowed for this customer (a set no real customer type has: patched, as mocked).
  no_zero = [VatRateOption(25, "25%", "standard_25"), VatRateOption(12, "12%", "reduced_12"), VatRateOption(6, "6%", "reduced_6")]
  monkeypatch.setattr(self_billed_sale, "get_permitted_vat_rates", lambda *_: no_zero)
  await seed(session, company, user)
  res = await client.post(URL, json={**VALID_BODY, "items": [{"description": "X", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 0}]})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_CREATE_VAT_RULE_VIOLATION"
  assert await invoices_of(session, company) == []


async def test_accepts_12_to_a_vat_validated_eu_business_taxed_where_performed(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  # A Stockholm hotel night self-billed by a German customer: 12 % Swedish VAT is lawful even though the picker default
  # for that customer is 0 %.
  await seed(session, company, user, customer_type="eu_business", vat_number="DE123456789", vat_number_validated=True, country="DE")
  res = await client.post(
    URL, json={**VALID_BODY, "items": [{"description": "Hotellnatt Stockholm", "quantity": 10, "unit": "st", "unit_price": 1000, "vat_rate": 12}]}
  )
  assert res.status_code == 200
  assert float(res.json()["data"]["total"]) == 11200


async def test_still_rejects_a_rate_that_is_not_a_swedish_vat_rate_at_all(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(URL, json={**VALID_BODY, "items": [{"description": "X", "quantity": 1, "unit": "st", "unit_price": 100, "vat_rate": 10}]})
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_returns_400_vat_breakdown_mismatch_with_the_rate_in_percent_when_the_stated_vat_does_not_fit(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  entries = spy_entries(monkeypatch)
  res = await client.post(URL, json={**VALID_BODY, "vat_breakdown": [{"vat_rate": 25, "vat_amount": 2600}]})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "VAT_BREAKDOWN_MISMATCH"
  assert {k: error["details"][k] for k in ("rate", "stated", "computed", "reason")} == {
    "rate": 25,
    "stated": 2600,
    "computed": 2500,
    "reason": "outside_tolerance",
  }
  assert entries == []
  assert await invoices_of(session, company) == []


async def test_returns_400_for_a_vat_breakdown_in_fractions(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(URL, json={**VALID_BODY, "vat_breakdown": [{"vat_rate": 0.25, "vat_amount": 2500}]})
  assert res.status_code == 400
  assert res.json()["type"] == "validation_error"


async def test_books_the_vat_the_document_states_within_the_tolerance(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await seed(session, company, user)
  res = await client.post(URL, json={**VALID_BODY, "vat_breakdown": [{"vat_rate": 25, "vat_amount": 2500.01}]})
  assert res.status_code == 200
  data = res.json()["data"]
  assert (float(data["vat_amount"]), float(data["total"])) == (2500.01, 12500.01)
  lines = await session.execute(
    text("SELECT account_number, debit_amount - credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY 1"),
    {"je": data["journal_entry_id"]},
  )
  assert [(account, float(net)) for account, net in lines] == [("1510", 12500.01), ("2611", -2500.01), ("3001", -10000)]


async def test_creates_a_self_billed_sale_books_it_skips_own_numbering_and_emits_invoice_created(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user, name="Stora Bolaget AB")
  await upsert_settings(session, company, user.id, next_invoice_number=7)
  entries = spy_entries(monkeypatch)
  emitted: list[str] = []
  real_emit = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    emitted.append(evt.type)
    return await real_emit(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  res = await client.post(URL, json=VALID_BODY)
  assert res.status_code == 200
  data = res.json()["data"]
  # Booked as a sale with the self-billing label and the counterparty's number.
  assert len(entries) == 1
  options = dict(entries[0][6])
  assert callable(options.pop("posting"))
  assert options == {"descriptionPrefix": "Självfaktura", "numberOverride": "KUND-55012"}
  assert data["journal_entry_id"]
  assert (data["invoice_number"], data["external_invoice_number"], data["is_self_billed"], data["status"]) == (None, "KUND-55012", True, "sent")
  # Never consumes our own invoice-number series.
  assert await session.scalar(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company}) == 7
  assert "invoice.created" in emitted


async def test_does_not_book_at_registration_under_kontantmetoden(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user, method="cash", entity="enskild_firma")
  entries = spy_entries(monkeypatch)
  res = await client.post(URL, json=VALID_BODY)
  assert res.status_code == 200
  assert entries == []
  assert res.json()["data"]["journal_entry_id"] is None


async def test_rolls_back_when_there_is_no_open_fiscal_period_for_the_invoice_date(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await seed(session, company, user, period=False)
  res = await client.post(URL, json=VALID_BODY)
  assert res.status_code == 400
  assert res.json() == {"error": "Ingen öppen bokföringsperiod för fakturadatumet", "type": "validation_error"}
  assert await invoices_of(session, company) == []


async def test_rejects_a_foreign_currency_self_billed_invoice_when_no_fx_rate_is_available(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await seed(session, company, user)
  entries = spy_entries(monkeypatch)
  res = await client.post(URL, json={**VALID_BODY, "currency": "EUR"})
  assert res.status_code == 400
  assert "växelkurs" in res.json()["error"].lower()
  # Never books a wrong-magnitude verifikat and never inserts the invoice.
  assert entries == []
  assert await invoices_of(session, company) == []
