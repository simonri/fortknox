"""Port of src/app/api/invoices/preview-pdf/__tests__/route.test.ts (51 cases, each it.each counted once):
POST /invoices/preview-pdf.

The TS queued the company settings, customer, cash account and original-invoice reads and mocked react-pdf, the
template, prepareInvoicePdfRender and Riksbanken. Here the rows are real, the template is `render_spy` (its props are
what the TS's lastRenderProps() read), prepare_invoice_pdf_render is wrapped to record its arguments, and Riksbanken's
fetch_exchange_rate is replaced as the TS mocked it (None unless a case says otherwise).
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.currency import riksbanken
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.invoices import preview_draft, render_invoice_pdf
from api.invoices.vat_rules import EXPORT_GOODS_NOTICE_SV
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account
from api.tests.invoicing.conftest import RenderSpy, insert_customer, insert_invoice, upsert_settings
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CUSTOMER_ID = UUID("6f1c2a3e-0000-4000-8000-000000000001")
ORIGINAL_ID = UUID("6f1c2a3e-0000-4000-8000-000000000002")
CASH_ACCOUNT_ID = UUID("6f1c2a3e-0000-4000-8000-000000000003")
URL = "/invoices/preview-pdf"

VALID_BODY: dict[str, Any] = {
  "customer_id": str(CUSTOMER_ID),
  "invoice_number": "2621",
  "invoice_date": "2026-07-21",
  "due_date": "2026-08-20",
  "currency": "SEK",
  "items": [{"description": "Konsulttjänst", "quantity": 1, "unit": "st", "unit_price": 14000, "vat_rate": 25}],
}


class Prepare:
  """prepareInvoicePdfRenderMock: the arguments of every call; the real function still runs."""

  def __init__(self) -> None:
    self.calls: list[tuple[Any, Any, dict[str, Any]]] = []


@pytest.fixture
def prepare(monkeypatch: pytest.MonkeyPatch) -> Prepare:
  spy = Prepare()
  real = render_invoice_pdf.prepare_invoice_pdf_render

  async def record(company: Any, currency: Any = None, **kwargs: Any) -> Any:
    spy.calls.append((company, currency, kwargs))
    return await real(company, currency, **kwargs)

  monkeypatch.setattr(render_invoice_pdf, "prepare_invoice_pdf_render", record)
  return spy


class Rates:
  def __init__(self) -> None:
    self.result: Any = None
    self.error: Exception | None = None
    self.calls: list[tuple[Any, Any]] = []


@pytest.fixture(autouse=True)
def rates(monkeypatch: pytest.MonkeyPatch) -> Rates:
  r = Rates()

  async def fetch(currency: str, date: Any, session: Any = None) -> Any:
    r.calls.append((currency, date))
    if r.error is not None:
      raise r.error
    return r.result

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)
  return r


async def seed(
  session: AsyncSession, company: UUID, user: User, *, customer: dict[str, Any] | None = None, with_customer: bool = True, **settings: Any
) -> None:
  """makeCompanySettings({company_name: 'Exempelbolaget Sverige', bankgiro: '123-4567'}) and makeCustomer({id, name: 'Kund ÅÄÖ AB'})."""
  await upsert_settings(
    session,
    company,
    user.id,
    **{
      "company_name": "Exempelbolaget Sverige",
      "bankgiro": "123-4567",
      "org_number": "199001011234",
      "vat_registered": True,
      "vat_number": "SE556012579001",
      "entity_type": "enskild_firma",
      **settings,
    },
  )
  if with_customer:
    values = {
      "id": CUSTOMER_ID,
      "customer_type": "swedish_business",
      "email": "kontakt@test.se",
      "org_number": "5566778899",
      "vat_number": "SE556677889901",
      "country": "SE",
      "language": "sv",
      **(customer or {}),
    }
    name = values.pop("name", "Kund ÅÄÖ AB")
    await insert_customer(session, company, user.id, name, **values)


async def post(client: httpx.AsyncClient, body: Any) -> httpx.Response:
  return await client.post(URL, json=body)


def filename(res: httpx.Response) -> str:
  from api.common.content_disposition import content_disposition_filename

  return content_disposition_filename(res.headers["content-disposition"])


async def test_returns_401_when_the_caller_is_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", URL, json=VALID_BODY)).status_code == 401


@pytest.mark.parametrize(
  "body",
  [
    pytest.param({**VALID_BODY, "items": [{**VALID_BODY["items"][0], "quantity": "två"}]}, id="a quantity that is not a number"),
    pytest.param({**VALID_BODY, "invoice_date": "2026-13-45"}, id="an impossible date"),
    pytest.param({**VALID_BODY, "customer_id": "customer-1"}, id="a customer id that is not a uuid"),
    pytest.param({**VALID_BODY, "document_type": "receipt"}, id="an unknown document type"),
    pytest.param({**VALID_BODY, "delivery_address": {"city": "Exempelstad", "country": "Norge"}}, id="a delivery country that is not an ISO code"),
  ],
)
async def test_returns_400_before_reading_or_rendering_anything(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, render_spy: RenderSpy, body: dict[str, Any]
) -> None:
  from api.invoices import pdf_endpoints

  reads: list[Any] = []

  async def build(*args: Any, **kwargs: Any) -> Any:
    reads.append(kwargs)
    raise AssertionError("nothing may be read")

  monkeypatch.setattr(pdf_endpoints, "build_invoice_preview_draft", build)
  res = await post(client, body)
  assert res.status_code == 400
  assert res.headers["cache-control"] == "private, no-store"
  assert reads == []
  assert render_spy.calls == []


async def test_returns_404_when_the_customer_does_not_exist(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user, with_customer=False)
  res = await post(client, VALID_BODY)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_NOT_FOUND"
  assert res.headers["cache-control"] == "private, no-store"
  assert render_spy.calls == []


async def test_returns_a_descriptive_utf8_filename_for_the_pdf_preview(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  res = await post(client, VALID_BODY)
  assert res.status_code == 200
  assert res.headers["content-type"] == "application/pdf"
  assert res.headers["cache-control"] == "private, no-store"
  assert "x-invoice-missing" not in res.headers
  assert filename(res) == "Exempelbolaget Sverige x Kund ÅÄÖ AB Faktura nr 2621 20260721.pdf"


async def test_reports_the_page_count_of_the_rendered_pdf(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  render_spy.buffer = (
    b"%PDF-1.3\n1 0 obj << /Type /Pages /Count 2 >> endobj\n"
    + b"2 0 obj << /Type /Page /Parent 1 0 R >> endobj\n"
    + b"3 0 obj << /Type /Page /Parent 1 0 R >> endobj\n"
  )
  res = await post(client, VALID_BODY)
  assert res.status_code == 200
  assert res.headers["x-invoice-page-count"] == "2"


async def test_passes_valid_until_through_for_a_quote_and_names_the_file_offert(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user, bankgiro=None)
  res = await post(client, {**VALID_BODY, "invoice_number": "OF-001", "document_type": "quote", "due_date": "2026-08-20", "valid_until": "2026-08-20"})
  # No payment account is needed for a quote: it is never a payment request.
  assert res.status_code == 200
  assert "x-invoice-missing" not in res.headers
  assert filename(res) == "Exempelbolaget Sverige x Kund ÅÄÖ AB Offert nr OF-001 20260721.pdf"
  assert render_spy.last.invoice["document_type"] == "quote"
  assert render_spy.last.invoice["valid_until"] == "2026-08-20"


async def test_prints_the_delivery_address_the_editor_is_filling_in_and_none_while_its_fields_are_empty(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  fields = {"name": "Exempelbutiken Centrum", "address_line1": "Provgatan 12", "address_line2": "", "postal_code": "", "city": "", "country": ""}
  assert (await post(client, {**VALID_BODY, "delivery_address": fields})).status_code == 200
  assert render_spy.last.invoice["delivery_address"] == {
    "name": "Exempelbutiken Centrum",
    "address_line1": "Provgatan 12",
    "address_line2": None,
    "postal_code": None,
    "city": None,
    "country": None,
  }

  assert (await post(client, {**VALID_BODY, "delivery_address": dict.fromkeys(fields, "")})).status_code == 200
  assert render_spy.last.invoice["delivery_address"] is None


async def test_leaves_valid_until_null_on_non_quote_documents(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  res = await post(client, {**VALID_BODY, "valid_until": "2026-08-20"})
  assert res.status_code == 200
  assert render_spy.last.invoice["valid_until"] is None


class TestHalfFilledDraft:
  async def test_renders_a_draft_without_rows_with_one_placeholder_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**VALID_BODY, "items": []})
    assert res.status_code == 200
    assert res.headers["x-invoice-missing"] == "rows"
    items = render_spy.last.items
    assert len(items) == 1
    assert (items[0]["line_type"], items[0]["description"], items[0]["line_total"]) == ("text", "Inga rader ännu", 0)
    assert render_spy.last.invoice["total"] == 0

  async def test_words_the_placeholder_row_in_the_customers_language(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, customer={"language": "en"})
    body = {k: v for k, v in VALID_BODY.items() if k != "items"}
    res = await post(client, body)
    assert res.status_code == 200
    assert render_spy.last.items[0]["description"] == "No rows yet"

  async def test_renders_a_draft_without_a_customer_with_the_sample_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**VALID_BODY, "customer_id": ""})
    assert res.status_code == 200
    assert res.headers["x-invoice-missing"] == "customer"
    assert render_spy.last.customer["name"] == "Exempel AB"

  async def test_names_every_gap_in_the_order_the_editor_shows_them(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, bankgiro=None, with_customer=False)
    res = await post(client, {"invoice_number": None, "items": []})
    assert res.status_code == 200
    assert res.headers["x-invoice-missing"] == "customer,rows,payee"

  async def test_renders_a_foreign_currency_draft_the_company_has_no_account_for(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, prepare: Prepare
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**VALID_BODY, "currency": "EUR"})
    assert res.status_code == 200
    assert res.headers["x-invoice-missing"] == "payee"
    assert len(render_spy.calls) == 1
    # The render is told not to refuse a draft without a payee.
    _, currency, kwargs = prepare.calls[-1]
    assert currency == "EUR"
    assert kwargs["payment_account_required"] is False
    assert kwargs["payee"] is None

  async def test_reports_the_payee_missing_when_the_only_method_stored_does_not_print(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, bankgiro=None, swish="1231234567", invoice_show_swish=False)
    res = await post(client, VALID_BODY)
    assert res.status_code == 200
    assert res.headers["x-invoice-missing"] == "payee"

  async def test_takes_a_printed_payment_link_as_payable_when_the_stored_bankgiro_is_hidden(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, invoice_show_bankgiro=False)
    res = await post(client, {**VALID_BODY, "payment_link_url": "https://pay.example.com/abc"})
    assert res.status_code == 200
    assert "x-invoice-missing" not in res.headers

  async def test_reports_the_payee_missing_when_only_a_bic_would_print(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, bankgiro=None, swish="1231234567", invoice_show_swish=False, bic="ESSESESS")
    res = await post(client, VALID_BODY)
    assert res.status_code == 200
    assert res.headers["x-invoice-missing"] == "payee"


class TestParityWithTheWritePath:
  async def test_carries_the_delivery_date_the_ore_rounding_override_and_the_qr_choice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**VALID_BODY, "delivery_date": "2026-07-01", "ore_rounding": False, "qr_mode": "none"})
    assert res.status_code == 200
    invoice = render_spy.last.invoice
    assert (invoice["delivery_date"], invoice["ore_rounding"], invoice["qr_mode"]) == ("2026-07-01", False, "none")
    assert res.headers["x-invoice-qr"] == "none:mode_none"

  async def test_inherits_the_company_ore_rounding_when_the_draft_states_none(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    await post(client, VALID_BODY)
    assert render_spy.last.invoice["ore_rounding"] is None

  async def test_keeps_text_rows_out_of_the_amounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    items = [
      VALID_BODY["items"][0],
      {"line_type": "text", "description": "Avser juli", "quantity": 3, "unit": "st", "unit_price": 999},
      # A row being typed: cleared number fields arrive as null.
      {"description": "", "quantity": None, "unit": "st", "unit_price": None},
    ]
    res = await post(client, {**VALID_BODY, "items": items})
    assert res.status_code == 200
    rendered = render_spy.last.items
    assert (rendered[1]["line_type"], rendered[1]["description"], rendered[1]["line_total"], rendered[1]["vat_amount"]) == ("text", "Avser juli", 0, 0)
    assert (rendered[2]["line_type"], rendered[2]["quantity"], rendered[2]["unit_price"], rendered[2]["line_total"]) == ("product", 0, 0, 0)
    assert render_spy.last.invoice["subtotal"] == 14000
    assert render_spy.last.invoice["total"] == 17500

  async def test_applies_the_invoices_own_vat_treatment_goods_exported_to_norway(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(
      client,
      {
        **VALID_BODY,
        "vat_treatment": "export",
        "delivery_country": "NO",
        "items": [{"description": "Maskin", "quantity": 1, "unit": "st", "unit_price": 50000}],
      },
    )
    assert res.status_code == 200
    assert render_spy.last.items[0]["vat_rate"] == 0
    invoice = render_spy.last.invoice
    assert {k: invoice[k] for k in ("vat_treatment", "moms_ruta", "reverse_charge_text", "vat_treatment_override", "delivery_country", "total")} == {
      "vat_treatment": "export",
      "moms_ruta": "36",
      "reverse_charge_text": EXPORT_GOODS_NOTICE_SV,
      "vat_treatment_override": "export",
      "delivery_country": "NO",
      "total": 50000,
    }

  async def test_refuses_a_vat_treatment_the_stated_facts_do_not_support(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**VALID_BODY, "vat_treatment": "export"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_REQUIRED"
    assert render_spy.calls == []

  async def test_states_no_vat_for_a_seller_outside_the_vat_register(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, vat_registered=False)
    res = await post(client, VALID_BODY)
    assert res.status_code == 200
    assert render_spy.last.items[0]["vat_rate"] == 0
    invoice = render_spy.last.invoice
    assert (invoice["vat_treatment"], invoice["vat_amount"], invoice["total"], invoice["reverse_charge_text"]) == ("exempt", 0, 14000, None)

  async def test_prints_the_chosen_bank_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, prepare: Prepare
  ) -> None:
    await seed(session, company, user, bankgiro=None)
    await insert_cash_account(session, company, id=CASH_ACCOUNT_ID, ledger_account="1930", invoice_payee=True, bank_name="SEB", bankgiro="5050-1055")
    res = await post(client, {**VALID_BODY, "payment_cash_account_id": str(CASH_ACCOUNT_ID)})
    assert res.status_code == 200
    assert "x-invoice-missing" not in res.headers
    invoice = render_spy.last.invoice
    assert invoice["payment_cash_account_id"] == str(CASH_ACCOUNT_ID)
    assert (invoice["payment_details"]["bankgiro"], invoice["payment_details"]["bank_name"]) == ("5050-1055", "SEB")
    _, currency, kwargs = prepare.calls[-1]
    assert currency == "SEK"
    assert kwargs["payee"]["bankgiro"] == "5050-1055"

  async def test_returns_400_for_a_chosen_account_that_cannot_be_printed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**VALID_BODY, "payment_cash_account_id": str(CASH_ACCOUNT_ID)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAYEE_ACCOUNT_INVALID"
    assert render_spy.calls == []

  async def test_states_the_sek_amounts_of_a_foreign_currency_draft_at_the_rate_of_its_taxable_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, rates: Rates
  ) -> None:
    import json

    await seed(session, company, user, invoice_payment_accounts=json.dumps({"EUR": {"iban": "SE4550000000058398257466", "bic": "ESSESESS"}}))
    rates.result = {"currency": "EUR", "rate": 11.0234, "date": "2026-06-30"}
    res = await post(
      client,
      {
        **VALID_BODY,
        "currency": "EUR",
        "delivery_date": "2026-07-01",
        "items": [{"description": "Workshop", "quantity": 1, "unit": "st", "unit_price": 1000, "vat_rate": 25}],
      },
    )
    assert res.status_code == 200
    assert "x-invoice-missing" not in res.headers
    assert res.headers["x-invoice-exchange-rate"] == "11.0234"
    assert res.headers["x-invoice-exchange-rate-date"] == "2026-06-30"
    # The taxable event is the delivery date when it is set (ML 8 kap.).
    currency, date = rates.calls[0]
    assert currency == "EUR"
    assert str(date)[:10] == "2026-07-01"
    invoice = render_spy.last.invoice
    assert (invoice["exchange_rate"], invoice["exchange_rate_date"], invoice["total"], invoice["total_sek"], invoice["vat_amount_sek"]) == (
      11.0234,
      "2026-06-30",
      1250,
      13779.25,
      2755.85,
    )

  async def test_renders_a_foreign_currency_draft_without_sek_amounts_when_no_rate_can_be_fetched(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy, rates: Rates
  ) -> None:
    import json

    await seed(session, company, user, invoice_payment_accounts=json.dumps({"EUR": {"iban": "SE4550000000058398257466"}}))
    rates.error = RuntimeError("Riksbanken 429")
    res = await post(client, {**VALID_BODY, "currency": "EUR"})
    assert res.status_code == 200
    assert "x-invoice-exchange-rate" not in res.headers
    assert (render_spy.last.invoice["exchange_rate"], render_spy.last.invoice["total_sek"]) == (None, None)


async def seed_original(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> None:
  """makeInvoice({id: ORIGINAL_ID, customer_id, invoice_number: '1043', status: 'sent', 10 000 + 2 500}) with its two
  rows stored out of order (sort_order 1 first)."""
  await insert_invoice(
    session,
    company,
    user.id,
    id=ORIGINAL_ID,
    customer_id=CUSTOMER_ID,
    **{"invoice_number": "1043", "status": "sent", **overrides},
  )
  for sort_order, description, quantity, unit, price in ((1, "Resa", 1, "st", 2000), (0, "Arbete", 8, "tim", 1000)):
    await session.execute(
      text("""
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
        VALUES (:i, :s, :d, :q, :u, :p, :t, 25, :v)
      """),
      {"i": ORIGINAL_ID, "s": sort_order, "d": description, "q": quantity, "u": unit, "p": price, "t": quantity * price, "v": quantity * price / 4},
    )


class TestCreditNotePreview:
  async def test_renders_the_kreditfaktura_of_the_invoice_with_its_reason_as_the_note(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    await seed_original(session, company, user)
    res = await post(client, {"credited_invoice_id": str(ORIGINAL_ID), "notes": "Fel antal timmar."})
    assert res.status_code == 200
    props = render_spy.last
    assert props.original_invoice_number == "1043"
    invoice = props.invoice
    assert {k: invoice[k] for k in ("invoice_number", "credited_invoice_id", "subtotal", "vat_amount", "total", "notes")} == {
      "invoice_number": "KR-1043",
      "credited_invoice_id": str(ORIGINAL_ID),
      "subtotal": -10000,
      "vat_amount": -2500,
      "total": -12500,
      "notes": "Fel antal timmar.",
    }
    assert [(i["description"], i["quantity"], i["line_total"]) for i in props.items] == [("Arbete", -8, -8000), ("Resa", -1, -2000)]
    assert "x-invoice-missing" not in res.headers
    assert "Kreditfaktura nr KR-1043" in filename(res)

  async def test_prints_the_default_reason_when_none_is_given(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    await seed_original(session, company, user)
    await post(client, {"credited_invoice_id": str(ORIGINAL_ID), "notes": "  "})
    assert render_spy.last.invoice["notes"] == "Krediterar faktura 1043"

  async def test_returns_404_when_the_invoice_to_credit_is_not_the_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {"credited_invoice_id": str(ORIGINAL_ID)})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "INVOICE_CREDIT_ORIGINAL_NOT_FOUND"
    assert render_spy.calls == []

  async def test_returns_400_for_a_document_that_is_not_a_faktura(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    await seed_original(session, company, user, document_type="quote")
    res = await post(client, {"credited_invoice_id": str(ORIGINAL_ID)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_CREDIT_NOT_INVOICE"


RUT_BODY: dict[str, Any] = {
  **VALID_BODY,
  "document_type": "invoice",
  "deduction_personnummer": "19900101-2385",
  "deduction_housing_designation": "Stockholm Kvarteret 1:2",
  "items": [
    {
      "description": "Städning",
      "quantity": 4,
      "unit": "tim",
      "unit_price": 500,
      "vat_rate": 25,
      "deduction_type": "rut",
      "labor_hours": 4,
      "work_type": "STAD",
    },
    {"description": "Rengöringsmedel", "quantity": 1, "unit": "st", "unit_price": 200, "vat_rate": 25},
  ],
}


class TestRotRutDeduction:
  async def test_computes_deduction_total_from_the_posted_items_and_carries_the_per_item_fields(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, RUT_BODY)
    assert res.status_code == 200
    invoice, items = render_spy.last.invoice, render_spy.last.items
    # 4 x 500 = 2 000 exkl. moms = 2 500 inkl. 25% moms; RUT = 50% = 1 250.
    assert invoice["deduction_total"] == 1250
    assert invoice["total"] == 2750
    assert invoice["deduction_personnummer_masked"] == "19900101-XXXX"
    assert "deduction_personnummer_last4" not in invoice
    assert "deduction_personnummer_encrypted" not in invoice
    assert {k: items[0][k] for k in ("deduction_type", "deduction_amount", "labor_hours", "work_type", "housing_designation")} == {
      "deduction_type": "rut",
      "deduction_amount": 1250,
      "labor_hours": 4,
      "work_type": "STAD",
      "housing_designation": "Stockholm Kvarteret 1:2",
    }
    assert (items[1]["deduction_type"], items[1]["deduction_amount"], items[1]["housing_designation"]) == (None, 0, None)

  async def test_carries_the_bostadsratt_fields_from_the_claim_card_onto_the_deduction_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    body = {
      **RUT_BODY,
      "deduction_housing_designation": "",
      "deduction_apartment_number": "1102",
      "deduction_brf_org_number": "769600-1234",
      "items": [{**RUT_BODY["items"][0], "deduction_type": "rot", "work_type": "MALNING"}],
    }
    res = await post(client, body)
    assert res.status_code == 200
    item = render_spy.last.items[0]
    assert (item["apartment_number"], item["brf_org_number"], item["housing_designation"]) == ("1102", "769600-1234", None)

  async def test_uses_the_deduction_base_inkl_moms_at_the_rate_the_line_is_rendered_with(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    # Skatteverket worked example: 18 000 kr arbetskostnad = 22 500 kr inkl. moms, ROT 30% = 6 750 kr.
    item = {
      "description": "Målning",
      "quantity": 1,
      "unit": "st",
      "unit_price": 18000,
      "vat_rate": 25,
      "deduction_type": "rot",
      "labor_hours": 30,
      "work_type": "MALNING",
    }
    res = await post(client, {**RUT_BODY, "items": [item]})
    assert res.status_code == 200
    assert render_spy.last.invoice["deduction_total"] == 6750
    assert render_spy.last.items[0]["deduction_amount"] == 6750

  async def test_falls_back_to_the_kundkort_personnummer_of_an_individual_customer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(
      session,
      company,
      user,
      customer={
        "customer_type": "individual",
        "org_number": None,
        "vat_number": None,
        "personal_number": encrypt_customer_personal_number("900101-2385"),
        "name": "Test AB",
      },
    )
    res = await post(client, {**RUT_BODY, "deduction_personnummer": ""})
    assert res.status_code == 200
    # The 10-digit kundkort value is expanded to 12 digits before masking, so the mask carries the full birth date.
    assert render_spy.last.invoice["deduction_personnummer_masked"] == "19900101-XXXX"

  async def test_masks_a_10_digit_typed_personnummer_with_the_full_birth_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**RUT_BODY, "deduction_personnummer": "900101-2385"})
    assert res.status_code == 200
    assert render_spy.last.invoice["deduction_personnummer_masked"] == "19900101-XXXX"

  async def test_shows_no_personnummer_for_a_half_typed_value_that_does_not_expand(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**RUT_BODY, "deduction_personnummer": "1990"})
    assert res.status_code == 200
    assert render_spy.last.invoice["deduction_personnummer_masked"] is None

  async def test_leaves_a_non_deduction_invoice_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, VALID_BODY)
    assert res.status_code == 200
    invoice, items = render_spy.last.invoice, render_spy.last.items
    assert (invoice["deduction_total"], invoice["deduction_personnummer_masked"], invoice["total"]) == (0, None, 17500)
    assert (items[0]["deduction_type"], items[0]["deduction_amount"]) == (None, 0)

  async def test_ignores_deduction_fields_on_non_invoice_document_types(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user)
    res = await post(client, {**RUT_BODY, "document_type": "proforma"})
    assert res.status_code == 200
    invoice, items = render_spy.last.invoice, render_spy.last.items
    assert (invoice["deduction_total"], invoice["deduction_personnummer_masked"]) == (0, None)
    assert (items[0]["deduction_type"], items[0]["deduction_amount"], items[0]["work_type"]) == (None, 0, None)

  async def test_does_not_compute_a_deduction_for_a_seller_that_is_not_vat_registered_on_vat_free_labor(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, vat_registered=False)
    res = await post(client, RUT_BODY)
    assert res.status_code == 200
    invoice, items = render_spy.last.invoice, render_spy.last.items
    # Base is the line total inkl. moms; with no output VAT the base is the bare 2 000 kr, RUT 50% = 1 000.
    assert items[0]["vat_rate"] == 0
    assert items[0]["deduction_amount"] == 1000
    assert invoice["deduction_total"] == 1000


class TestPaymentQr:
  """A bankgiro with a valid check digit and an org number: auto prints the bank-app code to a business customer."""

  async def preview(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, body: dict[str, Any]) -> httpx.Response:
    await seed(session, company, user, org_number="5566778899", bankgiro="5050-1055")
    return await post(client, body)

  async def test_renders_through_the_one_entry_point_and_names_the_resolved_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    res = await self.preview(client, session, company, user, VALID_BODY)
    assert res.status_code == 200
    assert res.headers["x-invoice-qr"] == "bank_app"
    qr = render_spy.last.payment_qr
    assert qr.kind == "bank_app"
    assert qr.vector is not None and qr.vector.size > 0

  async def test_applies_the_drafts_qr_mode_and_reports_why_it_prints_none(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    res = await self.preview(client, session, company, user, {**VALID_BODY, "qr_mode": "swish"})
    assert res.status_code == 200
    # The company has no Swish number: an explicit swish never falls back.
    assert res.headers["x-invoice-qr"] == "none:no_swish"
    assert render_spy.last.invoice["qr_mode"] == "swish"
    assert render_spy.last.payment_qr is None

  async def test_previews_what_the_issued_invoice_will_say_for_a_customer_with_an_autogiro_mandate_debited_no_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, org_number="5566778899", bankgiro="5050-1055")
    await session.execute(
      text("INSERT INTO autogiro_mandates (company_id, customer_id, payer_number, status, source) VALUES (:c, :k, '5501', 'active', 'manual')"),
      {"c": company, "k": CUSTOMER_ID},
    )
    res = await post(client, VALID_BODY)
    assert res.status_code == 200
    assert res.headers["x-invoice-qr"] == "none:autogiro"
    assert render_spy.last.invoice["autogiro_payer_number"] == "5501"

  async def test_inherits_the_company_default_when_qr_mode_is_null_or_empty(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, org_number="5566778899", bankgiro="5050-1055")
    for qr_mode in (None, ""):
      res = await post(client, {**VALID_BODY, "qr_mode": qr_mode})
      assert res.headers["x-invoice-qr"] == "bank_app"
      assert render_spy.last.invoice["qr_mode"] is None

  async def test_builds_the_bank_app_code_for_a_real_customer_only_when_a_number_is_sent(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    without_number = {k: v for k, v in VALID_BODY.items() if k != "invoice_number"}
    unnumbered = await self.preview(client, session, company, user, without_number)
    assert unnumbered.headers["x-invoice-qr"] == "none:no_invoice_number"
    assert render_spy.last.invoice["invoice_number"] is None
    sampled = await post(client, {**without_number, "invoice_number": "1"})
    assert sampled.headers["x-invoice-qr"] == "bank_app"
    assert render_spy.last.invoice["invoice_number"] == "1"

  async def test_returns_400_for_a_qr_mode_that_is_not_a_mode_before_rendering(self, client: httpx.AsyncClient, company: UUID, render_spy: RenderSpy) -> None:
    res = await post(client, {**VALID_BODY, "qr_mode": "all_three"})
    assert res.status_code == 400
    assert res.headers["cache-control"] == "private, no-store"
    assert render_spy.calls == []


async def test_marks_preview_generation_errors_as_private_and_non_cacheable(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
) -> None:
  await seed(session, company, user)
  render_spy.fail = RuntimeError("render failed")
  res = await post(client, VALID_BODY)
  assert res.status_code == 500
  assert res.headers["cache-control"] == "private, no-store"
  assert res.json() == {"error": "Kunde inte generera PDF-förhandsgranskning"}


def test_preview_draft_is_the_one_the_route_builds() -> None:
  from api.invoices import pdf_endpoints

  assert pdf_endpoints.build_invoice_preview_draft is preview_draft.build_invoice_preview_draft


class TestArticleNumberColumn:
  """The preview prints the article number the saved line would carry, read from the company's own article."""

  ARTICLE_ID = UUID("6f1c2a3e-0000-4000-8000-0000000000a1")
  LINE = VALID_BODY["items"][0]

  async def seed_article(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(
      text("INSERT INTO articles (id, user_id, company_id, name, article_number) VALUES (:id, :u, :c, 'Konsulttjänst', 'A-100')"),
      {"id": self.ARTICLE_ID, "u": user.id, "c": company},
    )

  async def test_gives_an_article_line_its_number_when_the_company_prints_article_numbers(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, invoice_show_article_number=True)
    await self.seed_article(session, company, user)
    res = await post(client, {**VALID_BODY, "items": [{**self.LINE, "article_id": str(self.ARTICLE_ID)}, self.LINE]})
    assert res.status_code == 200
    assert [item["article_number"] for item in render_spy.last.items] == ["A-100", None]

  async def test_gives_another_companys_article_no_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, invoice_show_article_number=True)
    await self.seed_article(session, await make_company(session, user, name="Other AB", active=False), user)
    res = await post(client, {**VALID_BODY, "items": [{**self.LINE, "article_id": str(self.ARTICLE_ID)}]})
    assert res.status_code == 200
    assert render_spy.last.items[0]["article_number"] is None

  async def test_reads_no_articles_while_the_setting_is_off(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, invoice_show_article_number=False)
    await self.seed_article(session, company, user)
    res = await post(client, {**VALID_BODY, "items": [{**self.LINE, "article_id": str(self.ARTICLE_ID)}]})
    assert res.status_code == 200
    assert render_spy.last.items[0]["article_number"] is None

  async def test_previews_without_the_number_when_the_article_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, invoice_show_article_number=True)
    await session.execute(text("ALTER TABLE articles RENAME TO articles_away"))
    res = await post(client, {**VALID_BODY, "items": [{**self.LINE, "article_id": str(self.ARTICLE_ID)}]})
    assert res.status_code == 200
    assert render_spy.last.items[0]["article_number"] is None

  async def test_previews_a_line_whose_article_link_is_not_a_uuid_as_a_line_without_a_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy
  ) -> None:
    await seed(session, company, user, invoice_show_article_number=True)
    res = await post(client, {**VALID_BODY, "items": [{**self.LINE, "article_id": "art-1"}]})
    assert res.status_code == 200
    assert (render_spy.last.items[0]["article_id"], render_spy.last.items[0]["article_number"]) == (None, None)
