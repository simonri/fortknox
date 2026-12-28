"""Ports of src/lib/invoices/__tests__/late-interest-invoices.test.ts (11) and
src/app/api/invoices/late-payment-interest/{,invoices/}__tests__/route.test.ts (4 and 5), over real late payments: the report and the
invoice builder run for real."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from api.common.dates import today_iso_stockholm
from api.currency import riksbanken
from api.invoices import late_interest_invoices
from api.invoices.late_interest_invoices import (
  LATE_INTEREST_ACCOUNT,
  CreatedLateInterestInvoices,
  LateInterestRefusal,
  create_late_interest_invoices,
  late_interest_line_text,
  late_interest_notes,
)
from api.models.user import User
from api.tests.fixtures.pg import scalar
from api.tests.invoicing.conftest import insert_customer, invoice_row, upsert_settings
from api.tests.invoicing.test_late_payment_interest_report import Books
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


async def customer(books: Books, name: str = "Kund AB", **columns: Any) -> UUID:
  return await insert_customer(books.session, books.company, books.user.id, name, customer_type="swedish_business", **columns)


async def create(books: Books, *invoices: UUID) -> CreatedLateInterestInvoices | LateInterestRefusal:
  return await create_late_interest_invoices(books.session, books.company, books.user.id, [str(i) for i in invoices], structlog.get_logger("test"))


async def created(books: Books, *invoices: UUID) -> list[dict[str, Any]]:
  result = await create(books, *invoices)
  assert isinstance(result, CreatedLateInterestInvoices)
  assert result.failed == []
  return result.created


async def lines(books: Books, invoice: str) -> list[dict[str, Any]]:
  rows = await books.session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i ORDER BY sort_order"), {"i": UUID(invoice)})
  return [dict(r) for r in rows.mappings()]


async def drafts(books: Books) -> int:
  return int(await scalar(books.session, "SELECT count(*) FROM invoices WHERE company_id = :c AND status = 'draft'", c=books.company))


def rate_of(monkeypatch: pytest.MonkeyPatch, rate: float | None) -> None:
  async def fetch(*_args: Any, **_kwargs: Any) -> Any:
    return None if rate is None else {"rate": rate, "date": "2026-11-27"}

  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)


@pytest.mark.asyncio
class TestCreateLateInterestInvoices:
  async def test_makes_one_unnumbered_draft_per_customer_and_claims_the_invoices(self, books: Books) -> None:
    await upsert_settings(books.session, books.company, books.user.id, vat_registered=True)
    kund = await customer(books)
    first = await books.paid_late("1042", customer_id=kund, invoice_marking="PO 77", your_reference="Anna")
    second = await books.paid_late("1043", customer_id=kund, invoice_marking="PO 77 ", your_reference="Bo")

    [draft] = await created(books, first, second, first)

    assert draft == {
      "invoice_id": draft["invoice_id"],
      "customer_id": str(kund),
      "customer_name": "Kund AB",
      "currency": "SEK",
      "total": Decimal("136.98"),
      "invoice_ids": [str(first), str(second)],
    }
    row = await invoice_row(books.session, UUID(draft["invoice_id"]))
    assert (row["status"], row["invoice_number"], row["is_late_interest_invoice"], row["user_id"]) == ("draft", None, True, books.user.id)
    # The charged invoices share their Märkning, so it carries over; their Er referens differ, so the card's.
    assert (row["invoice_marking"], row["your_reference"]) == ("PO 77", None)
    # 0 % lines on 8313, outside the scope of Swedish VAT.
    assert (row["vat_treatment"], row["vat_amount"], row["total"], row["journal_entry_id"]) == ("outside_scope", 0, Decimal("136.98"), None)
    assert [(i["quantity"], i["unit_price"], i["vat_rate"], i["revenue_account"]) for i in await lines(books, draft["invoice_id"])] == [
      (1, Decimal("68.49"), 0, LATE_INTEREST_ACCOUNT)
    ] * 2
    assert LATE_INTEREST_ACCOUNT == "8313"
    # Most charts start without 8313: the BAS account is seeded first.
    assert await scalar(books.session, "SELECT is_active FROM chart_of_accounts WHERE company_id = :c AND account_number = '8313'", c=books.company) is True
    for invoice in (first, second):
      assert str((await invoice_row(books.session, invoice))["late_interest_invoice_id"]) == draft["invoice_id"]

  async def test_keeps_currencies_apart_one_draft_per_customer_and_currency(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rate_of(monkeypatch, 11.2)
    kund = await customer(books)
    sek = await books.paid_late("1", customer_id=kund)
    eur = await books.paid_late("2", customer_id=kund, currency="EUR", exchange_rate=Decimal(11))
    result = await created(books, sek, eur)
    assert [(c["currency"], c["invoice_ids"]) for c in result] == [("SEK", [str(sek)]), ("EUR", [str(eur)])]

  @pytest.mark.parametrize("reason", ["not paid in full", "already on a räntefaktura", "without interest", "without a customer"])
  async def test_refuses_an_invoice_that_may_not_be_charged_and_writes_nothing(self, books: Books, reason: str) -> None:
    if reason == "not paid in full":
      invoice = await books.paid_late(status="partially_paid", remaining_amount=Decimal(10))
    elif reason == "already on a räntefaktura":
      invoice = await books.paid_late()
      await books.charge(invoice, await books.invoice("1060", is_late_interest_invoice=True, status="sent"))
    elif reason == "without interest":
      invoice = await books.invoice()
      await books.pay(invoice, on="2026-09-02", amount="0.01")
    else:
      invoice = await books.paid_late(customer_id=None)
    result = await create(books, invoice)
    assert isinstance(result, LateInterestRefusal)
    assert (result.code, result.details) == ("LATE_INTEREST_NOT_CHARGEABLE", {"invoice_ids": [str(invoice)]})
    assert await drafts(books) == 0
    assert await scalar(books.session, "SELECT count(*) FROM chart_of_accounts WHERE company_id = :c AND account_number = '8313'", c=books.company) == 0

  async def test_refuses_an_invoice_the_report_does_not_list(self, books: Books) -> None:
    listed, unknown = await books.paid_late(), uuid4()
    result = await create(books, listed, unknown)
    assert isinstance(result, LateInterestRefusal)
    assert result.details == {"invoice_ids": [str(unknown)]}
    assert await drafts(books) == 0

  async def test_states_no_treatment_for_a_seller_outside_the_vat_register(self, books: Books) -> None:
    await upsert_settings(books.session, books.company, books.user.id, vat_registered=False)
    [draft] = await created(books, await books.paid_late(customer_id=await customer(books)))
    row = await invoice_row(books.session, UUID(draft["invoice_id"]))
    assert row["vat_treatment"] != "outside_scope"
    assert row["vat_amount"] == 0

  async def test_drops_its_draft_when_another_click_charged_the_invoice_first(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    invoice = await books.paid_late(customer_id=await customer(books))
    other = await books.invoice(None, is_late_interest_invoice=True, status="draft")
    report = late_interest_invoices.get_late_payment_interest_report

    async def read_then_lose(*args: Any) -> dict[str, Any]:
      result = await report(*args)
      await books.charge(invoice, other)
      return result

    monkeypatch.setattr(late_interest_invoices, "get_late_payment_interest_report", read_then_lose)
    result = await create(books, invoice)

    assert isinstance(result, CreatedLateInterestInvoices)
    assert result.created == []
    assert [(f["code"], f["invoice_ids"]) for f in result.failed] == [("LATE_INTEREST_NOT_CHARGEABLE", [str(invoice)])]
    # The other click's draft is not a release (only a cancelled one is), and this one's draft is gone.
    assert await drafts(books) == 1
    assert (await invoice_row(books.session, invoice))["late_interest_invoice_id"] == other

  async def test_takes_over_an_invoice_whose_rantefaktura_was_cancelled(self, books: Books) -> None:
    invoice = await books.paid_late(customer_id=await customer(books))
    await books.charge(invoice, await books.invoice("1060", is_late_interest_invoice=True, status="cancelled"))
    [draft] = await created(books, invoice)
    assert str((await invoice_row(books.session, invoice))["late_interest_invoice_id"]) == draft["invoice_id"]

  async def test_tells_a_later_customers_database_error_beside_the_draft_already_made(self, books: Books) -> None:
    first = await books.paid_late("1", customer_id=await customer(books))
    andra = await customer(books, "Andra AB")
    second = await books.paid_late("2", customer_id=andra)
    with capture_logs() as logs:
      await books.session.execute(
        text("CREATE FUNCTION refuse_andra() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'connection reset'; END $$")
      )
      await books.session.execute(
        text(f"CREATE TRIGGER refuse_andra BEFORE INSERT ON invoices FOR EACH ROW WHEN (NEW.customer_id = '{andra}') EXECUTE FUNCTION refuse_andra()")
      )
      result = await create_late_interest_invoices(
        books.session, books.company, books.user.id, [str(first), str(second)], structlog.get_logger("late-interest")
      )
    assert isinstance(result, CreatedLateInterestInvoices)
    assert [c["invoice_ids"] for c in result.created] == [[str(first)]]
    assert result.failed == [
      {
        "customer_id": str(andra),
        "customer_name": "Andra AB",
        "currency": "SEK",
        "invoice_ids": [str(second)],
        "code": "INVOICE_CREATE_INSERT_FAILED",
      }
    ]
    assert [e["event"] for e in logs if e["log_level"] == "error"] == ["late interest draft failed on a database call"]

  async def test_creates_nothing_for_a_foreign_currency_without_a_riksbank_rate(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rate_of(monkeypatch, None)
    invoice = await books.paid_late(customer_id=await customer(books), currency="EUR", exchange_rate=Decimal(11))
    result = await create(books, invoice)
    assert isinstance(result, CreatedLateInterestInvoices)
    assert result.created == []
    assert [(f["code"], f["currency"]) for f in result.failed] == [("LATE_INTEREST_FX_RATE_UNAVAILABLE", "EUR")]
    assert await drafts(books) == 0


ROW = {"invoice_number": "1042", "due_date": "2026-09-01", "paid_late_amount": Decimal(12500), "currency": "SEK", "last_payment_date": "2026-09-21"}


class TestText:
  def test_names_the_invoice_its_due_date_what_was_paid_late_and_the_last_payment_in_the_customer_language(self) -> None:
    # sv-SE groups thousands with a no-break space.
    assert late_interest_line_text(ROW, "sv").replace("\u00a0", " ").replace("\u202f", " ") == (
      "Dröjsmålsränta faktura 1042 (förfallodag 2026-09-01): 12 500,00 SEK betalt för sent, sista betalning 2026-09-21"
    )
    assert late_interest_line_text(ROW, "en") == "Late payment interest, invoice 1042 (due 2026-09-01): 12,500.00 SEK paid late, last payment 2026-09-21"

  def test_says_how_the_interest_was_computed_the_statutory_rate_or_the_agreed_one(self) -> None:
    statutory = late_interest_notes(rate_is_override=False, lang="sv")
    assert statutory.startswith("Dröjsmålsränta enligt räntelagen: Riksbankens referensränta plus åtta procentenheter per år, från förfallodagen till")
    assert statutory.endswith("betalningsdagen för varje belopp som betalats för sent.")
    assert "avtalad räntesats, från förfallodagen" in late_interest_notes(rate_is_override=True, lang="sv")
    assert "reference rate plus eight percentage points" in late_interest_notes(rate_is_override=False, lang="en")
    assert "agreed rate, from the due date" in late_interest_notes(rate_is_override=True, lang="en")

  def test_says_a_private_person_is_charged_the_agreed_rate_only_up_to_the_consumer_ceiling(self) -> None:
    assert "högst referensräntan plus 20 procentenheter" in late_interest_notes(rate_is_override=True, lang="sv", consumer=True)
    assert "at most the reference rate plus 20 percentage points" in late_interest_notes(rate_is_override=True, lang="en", consumer=True)
    # The statutory rate (plus eight) is always under the ceiling: nothing to add.
    assert "plus åtta procentenheter per år" in late_interest_notes(rate_is_override=False, lang="sv", consumer=True)


REPORT_PATH = "/invoices/late-payment-interest"


@pytest.mark.asyncio
class TestReportRoute:
  async def test_returns_401_without_a_session(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", REPORT_PATH)).status_code == 401

  async def test_returns_400_on_an_as_of_that_is_not_a_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(REPORT_PATH, params={"as_of": "26/10/2026"})).status_code == 400

  async def test_answers_the_report_for_the_active_company_up_to_the_given_date(self, client: httpx.AsyncClient, books: Books) -> None:
    invoice = await books.paid_late()
    res = await client.get(REPORT_PATH, params={"as_of": "2026-09-30"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["as_of"], [(r["invoice_id"], r["interest"]) for r in data["paid_late"]]) == ("2026-09-30", [(str(invoice), 68.49)])
    # A payment after the date is ignored.
    assert (await client.get(REPORT_PATH, params={"as_of": "2026-09-20"})).json()["data"]["paid_late"] == []

  async def test_computes_up_to_today_in_stockholm_when_no_date_is_given(self, client: httpx.AsyncClient, company: UUID) -> None:
    before = today_iso_stockholm()
    assert before <= (await client.get(REPORT_PATH)).json()["data"]["as_of"] <= today_iso_stockholm()


PATH = "/invoices/late-payment-interest/invoices"


@pytest.mark.asyncio
class TestCreateRoute:
  async def test_returns_401_without_a_session(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", PATH)).status_code == 401

  @pytest.mark.parametrize("body", [{"invoice_ids": []}, {"invoice_ids": ["1042"]}, {}, {"invoice_ids": [str(UUID(int=i)) for i in range(501)]}])
  async def test_returns_400_on_a_malformed_body(self, client: httpx.AsyncClient, company: UUID, body: dict[str, Any]) -> None:
    assert (await client.post(PATH, json=body)).status_code == 400

  async def test_returns_409_when_an_invoice_may_no_longer_be_charged(self, client: httpx.AsyncClient, books: Books) -> None:
    invoice = await books.paid_late(status="partially_paid", remaining_amount=Decimal(10))
    res = await client.post(PATH, json={"invoice_ids": [str(invoice)]})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "LATE_INTEREST_NOT_CHARGEABLE")
    assert res.json()["error"]["details"] == {"invoice_ids": [str(invoice)]}

  async def test_answers_the_failure_when_no_draft_could_be_made(self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rate_of(monkeypatch, None)
    invoice = await books.paid_late(customer_id=await customer(books), currency="EUR", exchange_rate=Decimal(11))
    res = await client.post(PATH, json={"invoice_ids": [str(invoice)]})
    assert (res.status_code, res.json()["error"]["code"]) == (502, "LATE_INTEREST_FX_RATE_UNAVAILABLE")
    details = res.json()["error"]["details"]
    assert (details["currency"], details["failed"][0]["invoice_ids"]) == ("EUR", [str(invoice)])

  async def test_creates_the_drafts_for_the_active_company_and_the_signed_in_user(self, client: httpx.AsyncClient, books: Books) -> None:
    invoice = await books.paid_late(customer_id=await customer(books))
    res = await client.post(PATH, json={"invoice_ids": [str(invoice), str(invoice)]})
    assert res.status_code == 201
    [draft] = res.json()["data"]["created"]
    assert (draft["total"], draft["invoice_ids"], res.json()["data"]["failed"]) == (68.49, [str(invoice)], [])
    row = await invoice_row(books.session, UUID(draft["invoice_id"]))
    assert (row["company_id"], row["user_id"]) == (books.company, books.user.id)
