"""The TS suites of the small libs invoicing.delta.03 ported early:

  invoice-parties.test.ts           TestHasPostalAddress, TestInvoicePartiesVerdict, TestSimplifiedInvoiceWarning (31)
  voucher-label.test.ts             TestParseVoucherNumber, TestVoucherNumberMatches (5)
  payment-reference-fields.test.ts  TestInvoicePaymentReferenceFields, TestWithPaymentReference (12)
  invoice-sent-event.test.ts        TestEmitInvoiceSent (4)

The reads of with_payment_reference run against the database; a failed read is a statement the database refuses.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.events.bus import event_bus
from api.invoices import invoice_sent_event, payment_reference_fields
from api.invoices.invoice_parties import (
  BUYER_ADDRESS_MISSING_WARNING,
  SELLER_ADDRESS_MISSING_WARNING,
  has_postal_address,
  invoice_parties_verdict,
  simplified_invoice_warning,
)
from api.invoices.invoice_sent_event import emit_invoice_sent
from api.invoices.payment_accounts import company_with_invoice_payment_account
from api.invoices.payment_reference_fields import invoice_payment_reference_fields, with_payment_reference
from api.invoices.payment_rows import build_invoice_payment_rows
from api.invoices.voucher_label import VoucherNumber, parse_voucher_number, voucher_number_matches
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, upsert_settings
from api.webhooks.handler import minimise_payload
from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ADDRESS = {"address_line1": "Testgatan 1", "address_line2": None, "postal_code": "111 22", "city": "Stockholm"}
NO_ADDRESS = {"address_line1": None, "address_line2": None, "postal_code": None, "city": None}


def company_settings(**overrides: Any) -> dict[str, Any]:
  return {
    "company_name": "Test Firma",
    "org_number": "199001011234",
    "vat_registered": True,
    "vat_number": "SE199001011234 01",
    "bankgiro": None,
    "plusgiro": None,
    **ADDRESS,
    **overrides,
  }


def customer(**overrides: Any) -> dict[str, Any]:
  return {"name": "Test AB", "customer_type": "swedish_business", "country": "SE", **ADDRESS, **overrides}


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "document_type": "invoice",
    "credited_invoice_id": None,
    "currency": "SEK",
    "exchange_rate": None,
    "total": 12500,
    "total_sek": None,
    "vat_treatment": "standard_25",
    **overrides,
  }


SELLER = company_settings()
MOMSFRI = company_settings(vat_registered=False, vat_number=None)
BARE = company_settings(**NO_ADDRESS)
PRIVATE_PERSON = customer(**NO_ADDRESS, customer_type="individual")


class TestHasPostalAddress:
  def test_needs_a_street_line_and_a_postal_code_or_a_town(self) -> None:
    assert has_postal_address({"address_line1": "Storgatan 1", "postal_code": "111 22", "city": "Stockholm"}) is True
    assert has_postal_address({"address_line1": "Main Street 5", "city": "Dublin"}) is True
    assert has_postal_address({"address_line1": "Storgatan 1", "postal_code": "111 22"}) is True
    assert has_postal_address({"address_line1": "Storgatan 1"}) is False

  def test_reads_a_street_on_the_second_line_too(self) -> None:
    assert has_postal_address({"address_line1": " ", "address_line2": "Box 123", "postal_code": "111 22"}) is True

  def test_takes_a_postal_code_and_a_town_without_a_street(self) -> None:
    assert has_postal_address({"postal_code": "171 94", "city": "Solna"}) is True
    assert has_postal_address({"address_line1": "  ", "postal_code": "111 22", "city": "Stockholm"}) is True

  def test_refuses_a_town_a_postal_code_or_a_state_alone(self) -> None:
    assert has_postal_address({"postal_code": "111 22"}) is False
    assert has_postal_address({"city": "Stockholm"}) is False
    assert has_postal_address({"postal_code": " ", "city": "Stockholm"}) is False
    assert has_postal_address({"address_line1": "1 Main St", "address_state": "WA", "country": "US"}) is False
    assert has_postal_address({}) is False


class TestInvoicePartiesVerdict:
  def test_is_ok_with_both_parties_named(self) -> None:
    assert invoice_parties_verdict(invoice(), customer(), SELLER) == "ok"

  # A förenklad faktura: at most 4 000 kr including moms (26 § p.1).

  def test_warns_without_refusing_for_a_buyer_without_an_address(self) -> None:
    assert invoice_parties_verdict(invoice(total=1250), customer(**NO_ADDRESS), SELLER) == "buyer_missing_simplified"

  def test_holds_at_exactly_4000_kr_and_refuses_one_ore_over(self) -> None:
    assert invoice_parties_verdict(invoice(total=4000), customer(**NO_ADDRESS), SELLER) == "buyer_missing_simplified"
    assert invoice_parties_verdict(invoice(total=4000.01), customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_reads_the_stored_sek_total_of_a_foreign_invoice(self) -> None:
    eur = invoice(currency="EUR", total=300, total_sek=4100, exchange_rate=11.5)
    assert invoice_parties_verdict(eur, customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_refuses_a_foreign_total_that_cannot_be_stated_in_kronor(self) -> None:
    eur = invoice(currency="EUR", total=10, total_sek=None, exchange_rate=None)
    assert invoice_parties_verdict(eur, customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_leaves_out_the_seller_address_too_while_something_identifies_the_seller(self) -> None:
    assert invoice_parties_verdict(invoice(total=1250), customer(), BARE) == "seller_missing_simplified"
    # The company comes first: its details are one fix for every invoice.
    assert invoice_parties_verdict(invoice(total=1250), customer(**NO_ADDRESS), BARE) == "seller_missing_simplified"
    number_only = company_settings(**NO_ADDRESS, company_name=None)
    assert invoice_parties_verdict(invoice(total=1250), customer(), number_only) == "seller_missing_simplified"

  def test_refuses_a_seller_that_nothing_identifies(self) -> None:
    anonymous = company_settings(**NO_ADDRESS, company_name=" ", org_number=None, vat_number=None)
    assert invoice_parties_verdict(invoice(total=1250), customer(), anonymous) == "seller_missing"

  def test_lets_a_non_eu_business_go_without_an_address(self) -> None:
    buyer = customer(**NO_ADDRESS, customer_type="non_eu_business", country="NO")
    assert invoice_parties_verdict(invoice(total=500, vat_treatment="export"), buyer, SELLER) == "buyer_missing_simplified"

  def test_lets_a_domestic_reverse_charge_go_without_the_buyer_address(self) -> None:
    # 27 § excludes only an EU buyer.
    assert invoice_parties_verdict(invoice(total=1000, vat_treatment="reverse_charge_domestic"), customer(**NO_ADDRESS), SELLER) == "buyer_missing_simplified"
    assert invoice_parties_verdict(invoice(total=12500, vat_treatment="reverse_charge_domestic"), customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_lets_an_eu_business_charged_swedish_moms_go_without_an_address(self) -> None:
    buyer = customer(**NO_ADDRESS, customer_type="eu_business", country="DE")
    assert invoice_parties_verdict(invoice(total=1250), buyer, SELLER) == "buyer_missing_simplified"

  # A seller under the small-business exemption (26 § p.4).

  def test_a_momsfri_seller_may_issue_a_forenklad_faktura_at_any_amount(self) -> None:
    row = invoice(total=50000, vat_amount=0, vat_treatment="exempt")
    assert invoice_parties_verdict(row, customer(**NO_ADDRESS), MOMSFRI) == "buyer_missing_simplified"

  def test_a_momsfri_seller_never_to_an_eu_business_which_pays_the_vat_in_its_own_country(self) -> None:
    buyer = customer(**NO_ADDRESS, customer_type="eu_business", country="DE")
    assert invoice_parties_verdict(invoice(total=500, vat_treatment="exempt"), buyer, MOMSFRI) == "buyer_missing"

  # Where the buyer in another EU country pays the VAT (27 §).

  def test_refuses_a_reverse_charge_sale_at_any_amount_for_either_party(self) -> None:
    reverse_charge = invoice(total=500, vat_treatment="reverse_charge")
    assert invoice_parties_verdict(reverse_charge, customer(**NO_ADDRESS, customer_type="eu_business", country="DE"), SELLER) == "buyer_missing"
    assert invoice_parties_verdict(reverse_charge, customer(customer_type="eu_business", country="DE"), BARE) == "seller_missing"

  # A private buyer (10 and 11 §§).

  def test_asks_nothing_of_an_invoice_to_a_private_person(self) -> None:
    assert invoice_parties_verdict(invoice(items=[]), PRIVATE_PERSON, SELLER) == "ok"
    assert invoice_parties_verdict(invoice(items=[]), PRIVATE_PERSON, BARE) == "ok"
    in_finland = customer(**NO_ADDRESS, customer_type="individual", country="FI")
    assert invoice_parties_verdict(invoice(total=500, items=[]), in_finland, SELLER) == "ok"

  def test_asks_for_both_when_the_lines_were_not_loaded_as_for_construction_work(self) -> None:
    assert invoice_parties_verdict(invoice(), PRIVATE_PERSON, SELLER) == "buyer_missing"

  def test_asks_for_both_on_construction_work_a_rot_or_gron_teknik_line(self) -> None:
    for deduction in ("rot", "gron_teknik"):
      assert invoice_parties_verdict(invoice(items=[{"deduction_type": deduction}]), PRIVATE_PERSON, SELLER) == "buyer_missing"
      assert invoice_parties_verdict(invoice(total=3000, items=[{"deduction_type": deduction}]), PRIVATE_PERSON, SELLER) == "buyer_missing_simplified"

  def test_asks_nothing_of_a_rut_line_which_is_not_construction_work(self) -> None:
    assert invoice_parties_verdict(invoice(items=[{"deduction_type": "rut"}]), PRIVATE_PERSON, SELLER) == "ok"

  # An exempt supply (12 §).

  AT_ZERO = ({"vat_rate": 0, "line_type": "product"}, {"vat_rate": 25, "line_type": "text"})

  def test_asks_nothing_of_a_domestic_sale_whose_every_priced_line_is_at_zero(self) -> None:
    rent = invoice(total=15000, vat_amount=0, items=list(self.AT_ZERO))
    assert invoice_parties_verdict(rent, customer(**NO_ADDRESS), SELLER) == "ok"
    assert invoice_parties_verdict(rent, customer(**NO_ADDRESS), BARE) == "ok"

  def test_asks_for_both_once_any_priced_line_carries_a_rate(self) -> None:
    mixed = invoice(total=15000, items=[*self.AT_ZERO, {"vat_rate": 25, "line_type": "product"}])
    assert invoice_parties_verdict(mixed, customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_reads_the_rates_not_the_rounded_vat(self) -> None:
    rounded = invoice(total=4000.01, vat_amount=0, items=[{"vat_rate": 25, "line_type": "product"}])
    assert invoice_parties_verdict(rounded, customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_takes_no_sale_as_exempt_when_its_lines_were_not_loaded_or_none_is_priced(self) -> None:
    assert invoice_parties_verdict(invoice(total=15000, vat_amount=0), customer(**NO_ADDRESS), SELLER) == "buyer_missing"
    text_only = invoice(total=15000, vat_amount=0, items=[{"vat_rate": 0, "line_type": "text"}])
    assert invoice_parties_verdict(text_only, customer(**NO_ADDRESS), SELLER) == "buyer_missing"

  def test_keeps_asking_for_a_zero_rated_reverse_charge_or_export(self) -> None:
    builder = invoice(total=15000, vat_treatment="reverse_charge_domestic", items=list(self.AT_ZERO))
    assert invoice_parties_verdict(builder, customer(**NO_ADDRESS), SELLER) == "buyer_missing"
    exported = invoice(total=15000, vat_treatment="export", items=list(self.AT_ZERO))
    assert invoice_parties_verdict(exported, customer(**NO_ADDRESS, customer_type="non_eu_business", country="NO"), SELLER) == "buyer_missing"

  def test_refuses_a_buyer_without_a_name_on_a_full_faktura(self) -> None:
    assert invoice_parties_verdict(invoice(), customer(name=" "), SELLER) == "buyer_missing"

  def test_names_the_seller_first_on_a_full_faktura(self) -> None:
    assert invoice_parties_verdict(invoice(), customer(**NO_ADDRESS), BARE) == "seller_missing"

  def test_reads_nothing_into_a_customer_the_caller_did_not_select(self) -> None:
    assert invoice_parties_verdict(invoice(), None, SELLER) == "ok"

  def test_asks_nothing_of_a_credit_note(self) -> None:
    assert invoice_parties_verdict(invoice(total=-12500), customer(**NO_ADDRESS), BARE) == "ok"
    assert invoice_parties_verdict(invoice(credited_invoice_id="inv-0"), customer(**NO_ADDRESS), BARE) == "ok"


class TestSimplifiedInvoiceWarning:
  def test_names_the_party_a_forenklad_faktura_leaves_out_and_nothing_else(self) -> None:
    assert simplified_invoice_warning("seller_missing_simplified") is SELLER_ADDRESS_MISSING_WARNING
    assert simplified_invoice_warning("buyer_missing_simplified") is BUYER_ADDRESS_MISSING_WARNING
    assert [simplified_invoice_warning(verdict) for verdict in ("ok", "seller_missing", "buyer_missing")] == [None, None, None]


class TestParseVoucherNumber:
  @pytest.mark.parametrize(
    ("named", "series", "number"),
    [
      ("A17", "A", 17),
      ("a17", "A", 17),
      ("A-17", "A", 17),
      ("A 17", "A", 17),
      (" A - 17 ", "A", 17),
      ("LÖ12", "LÖ", 12),
      ("A_IM-7", "A_IM", 7),
      # A series that ends in a digit is named with the picker's own hyphen form.
      ("SAVEQ4-12", "SAVEQ4", 12),
      ("17", None, 17),
    ],
  )
  def test_reads(self, named: str, series: str | None, number: int) -> None:
    assert parse_voucher_number(named) == VoucherNumber(series=series, number=number)

  @pytest.mark.parametrize("named", ["", "   ", "Konstaterade kundförluster", "A", "A-", "0", "A-0", "12.5", "A-17-1"])
  def test_names_no_voucher(self, named: str) -> None:
    assert parse_voucher_number(named) is None

  def test_reads_none_as_nothing(self) -> None:
    assert parse_voucher_number(None) is None


class TestVoucherNumberMatches:
  def test_matches_the_number_in_the_named_series_whatever_its_case(self) -> None:
    wanted = VoucherNumber("A", 17)
    assert [voucher_number_matches(wanted, *v) for v in (("A", 17), ("a", 17), ("B", 17), ("A", 170))] == [True, True, False, False]

  def test_without_a_series_matches_the_number_in_every_series(self) -> None:
    wanted = VoucherNumber(None, 17)
    assert [voucher_number_matches(wanted, *v) for v in (("B", 17), (None, 17), ("B", None))] == [True, True, False]


# ── payment-reference-fields ─────────────────────────────────────────────────────────────────────────────────────────

BANKGIRO = "5050-1055"
NONE = {"payment_reference": None, "payment_reference_type": None}


def owed(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoice_number": "0073",
    "document_type": "invoice",
    "credited_invoice_id": None,
    "total": 1250,
    "currency": "SEK",
    **overrides,
  }


def with_giro(**overrides: Any) -> dict[str, Any]:
  return company_settings(bankgiro=BANKGIRO, **overrides)


def reference(value: str, kind: str) -> dict[str, Any]:
  return {"payment_reference": value, "payment_reference_type": kind}


def printed_reference(company: dict[str, Any], row: dict[str, Any], facts: dict[str, Any]) -> Any:
  return build_invoice_payment_rows(
    company=company_with_invoice_payment_account(company, row["currency"], facts.get("payment_details")),
    invoice={"invoice_number": row["invoice_number"], "currency": row["currency"], "payment_link_url": None},
    lang="en" if facts.get("language") == "en" else "sv",
  )[-1]


class TestInvoicePaymentReferenceFields:
  def test_is_the_ocr_reference_of_a_swedish_invoice_that_prints_a_giro(self) -> None:
    assert invoice_payment_reference_fields(owed(), {}, with_giro()) == reference("00737", "ocr")
    assert invoice_payment_reference_fields(owed(invoice_number="F-2026-0042"), {"language": "sv"}, with_giro()) == reference("202600425", "ocr")

  def test_carries_the_length_digit_when_the_companys_ocr_prints_one_as_the_pdf_does(self) -> None:
    company = with_giro(invoice_ocr_length_digit=True)
    row = owed(invoice_number="1042")
    assert invoice_payment_reference_fields(row, {}, company) == reference("104265", "ocr")
    printed = printed_reference(company, row, {})
    assert (printed.key, printed.value) == ("ocr", "104265")

  def test_is_the_invoice_number_when_the_pdf_prints_no_ocr(self) -> None:
    as_number = reference("0073", "invoice_number")
    # No giro to pay an OCR to; the OCR turned off; the giro hidden; an English invoice; no settings row.
    assert invoice_payment_reference_fields(owed(), {}, company_settings()) == as_number
    assert invoice_payment_reference_fields(owed(), {}, with_giro(invoice_show_ocr=False)) == as_number
    assert invoice_payment_reference_fields(owed(), {}, with_giro(invoice_show_bankgiro=False)) == as_number
    assert invoice_payment_reference_fields(owed(), {"language": "en"}, with_giro()) == as_number
    assert invoice_payment_reference_fields(owed(), {}, None) == as_number

  def test_follows_the_invoices_own_frozen_payee_before_the_companys(self) -> None:
    assert invoice_payment_reference_fields(owed(), {"payment_details": {"bankgiro": BANKGIRO}}, company_settings()) == reference("00737", "ocr")
    own = {"payment_details": {"iban": "SE4550000000058398257466"}}
    assert invoice_payment_reference_fields(owed(), own, with_giro()) == reference("0073", "invoice_number")

  def test_never_lends_the_sek_giro_to_a_foreign_currency_invoice(self) -> None:
    assert invoice_payment_reference_fields(owed(currency="EUR"), {}, with_giro()) == reference("0073", "invoice_number")

  @pytest.mark.parametrize(
    ("row", "facts"),
    [
      pytest.param(owed(invoice_number=None), {}, id="a draft without a number"),
      pytest.param(owed(invoice_number="KR-0073", credited_invoice_id="inv-0", total=-1250), {}, id="a credit note linked to its original"),
      pytest.param(owed(total=-1250), {}, id="a credit note imported without a link"),
      pytest.param(owed(invoice_number="OF-0073", document_type="quote"), {}, id="a quote"),
      pytest.param(owed(document_type="proforma"), {}, id="a proforma"),
      pytest.param(owed(document_type="delivery_note"), {}, id="a delivery note"),
      pytest.param(owed(), {"autogiro_payer_number": "4711"}, id="an invoice Bankgirot debits by Autogiro"),
    ],
  )
  def test_is_null_on(self, row: dict[str, Any], facts: dict[str, Any]) -> None:
    assert invoice_payment_reference_fields(row, facts, with_giro()) == NONE

  @pytest.mark.parametrize(
    ("company", "facts"),
    [
      pytest.param(with_giro(), {}, id="a printed bankgiro"),
      pytest.param(company_settings(plusgiro="123456-6"), {}, id="a printed plusgiro"),
      pytest.param(company_settings(), {}, id="no giro"),
      pytest.param(with_giro(invoice_show_ocr=False), {}, id="the OCR turned off"),
      pytest.param(with_giro(), {"language": "en"}, id="an English customer"),
      pytest.param(company_settings(), {"payment_details": {"bankgiro": BANKGIRO}}, id="a payee of its own"),
    ],
  )
  def test_equals_the_reference_row_the_pdf_prints(self, company: dict[str, Any], facts: dict[str, Any]) -> None:
    row = owed(invoice_number="F-2026-0042")
    printed = printed_reference(company, row, facts)
    assert invoice_payment_reference_fields(row, facts, company) == reference(printed.value, "ocr" if printed.key == "ocr" else "invoice_number")


@pytest.fixture
def statements(session: AsyncSession) -> Any:
  """tables(): the statements the session sent while the fixture is read."""
  seen: list[str] = []

  def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    if statement.lstrip().upper().startswith("SELECT"):
      seen.append(statement)

  assert session.bind is not None
  engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.bind.sync_connection
  sa_event.listen(engine, "before_cursor_execute", record)
  yield seen
  sa_event.remove(engine, "before_cursor_execute", record)


async def refused_read(*args: Any, **kwargs: Any) -> Any:
  raise RuntimeError("boom")


class TestWithPaymentReference:
  pytestmark = pytest.mark.asyncio

  async def test_reads_nothing_when_no_row_can_carry_a_reference(self, session: AsyncSession, company: UUID, statements: list[str]) -> None:
    rows = await with_payment_reference(
      session,
      company,
      [owed(id="draft", invoice_number=None), owed(id="credit", credited_invoice_id="inv-0", total=-1250), owed(id="quote", document_type="quote")],
    )
    assert statements == []
    assert [(r["id"], r["payment_reference"], r["payment_reference_type"]) for r in rows] == [
      ("draft", None, None),
      ("credit", None, None),
      ("quote", None, None),
    ]

  async def test_adds_the_reference_of_each_invoice_from_the_company_settings_and_its_own_facts(
    self, session: AsyncSession, company: UUID, user: User, statements: list[str]
  ) -> None:
    await upsert_settings(session, company, user.id, bankgiro=BANKGIRO)
    swedish = await insert_customer(session, company, user.id, "Svensk AB", language="sv")
    english = await insert_customer(session, company, user.id, "English Ltd", language="en")
    sv = await insert_invoice(session, company, user.id, status="sent", invoice_number="1042", customer_id=swedish)
    en = await insert_invoice(session, company, user.id, status="sent", invoice_number="1043", customer_id=english)
    # A draft takes the payer number of its customer's active mandate and keeps it when issued.
    payer = await insert_customer(session, company, user.id, "Autogiro AB", language="sv")
    await session.execute(
      text("INSERT INTO autogiro_mandates (company_id, customer_id, payer_number, status, source) VALUES (:c, :cu, '4711', 'active', 'manual')"),
      {"c": company, "cu": payer},
    )
    autogiro = await insert_invoice(session, company, user.id, status="draft", invoice_number="1044", customer_id=payer)
    statements.clear()
    rows = await with_payment_reference(
      session,
      company,
      [
        owed(id=str(sv), invoice_number="1042"),
        owed(id="draft", invoice_number=None),
        owed(id=str(en), invoice_number="1043"),
        owed(id=str(autogiro), invoice_number="1044"),
      ],
    )
    assert [(r["id"], r["payment_reference"], r["payment_reference_type"]) for r in rows] == [
      (str(sv), "10421", "ocr"),
      ("draft", None, None),
      (str(en), "1043", "invoice_number"),
      (str(autogiro), None, None),
    ]
    # The rows keep every column they came with; one settings read and one read of the facts.
    assert rows[0] == {**owed(id=str(sv), invoice_number="1042"), **reference("10421", "ocr")}
    assert len(statements) == 2

  async def test_takes_the_settings_row_a_door_already_holds_instead_of_reading_it(self, session: AsyncSession, company: UUID, user: User) -> None:
    # A read would answer a company without a giro.
    await upsert_settings(session, company, user.id, bankgiro=None)
    id_ = await insert_invoice(session, company, user.id, status="sent", invoice_number="0073")
    [row] = await with_payment_reference(session, company, [owed(id=str(id_))], company=with_giro())
    assert {k: row[k] for k in NONE} == reference("00737", "ocr")

  async def test_reports_no_reference_for_a_row_whose_facts_did_not_come_back(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, bankgiro=BANKGIRO)
    [row] = await with_payment_reference(session, company, [owed(id=str(uuid4()))])
    assert {k: row[k] for k in NONE} == NONE

  async def test_throws_instead_of_guessing_when_the_settings_or_the_facts_cannot_be_read(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with pytest.raises(Exception, match="invalid"):
      async with session.begin_nested():
        await with_payment_reference(session, company, [owed(id="not-a-uuid")], company=with_giro())
    monkeypatch.setattr(payment_reference_fields, "select_one", refused_read)
    with pytest.raises(RuntimeError, match="boom"):
      await with_payment_reference(session, company, [owed(id=str(uuid4()))])


# ── invoice-sent-event ───────────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  emitted: list[Any] = []

  async def emit(evt: Any, **kwargs: Any) -> None:
    emitted.append(evt)

  monkeypatch.setattr(event_bus, "emit", emit)
  return emitted


class TestEmitInvoiceSent:
  pytestmark = pytest.mark.asyncio

  async def issue(self, session: AsyncSession, company: UUID, user: User, settings: dict[str, Any]) -> str:
    id_ = str(await insert_invoice(session, company, user.id, status="sent", invoice_number="1042"))
    row = owed(id=id_, invoice_number="1042", status="draft")
    await emit_invoice_sent(session, company_id=company, user_id=user.id, invoice=row, settings=settings, log=structlog.get_logger())
    return id_

  async def test_emits_the_invoice_at_status_sent_with_the_reference_its_pdf_prints(
    self, session: AsyncSession, company: UUID, user: User, sent: list[Any]
  ) -> None:
    id_ = await self.issue(session, company, user, with_giro())
    [evt] = sent
    assert (evt.type, evt.payload.company_id, evt.payload.user_id) == ("invoice.sent", str(company), str(user.id))
    assert evt.payload.invoice == owed(id=id_, invoice_number="1042", status="sent", **reference("10421", "ocr"))

  async def test_reaches_a_webhook_receiver_the_outbound_projection_keeps_both_fields(
    self, session: AsyncSession, company: UUID, user: User, sent: list[Any]
  ) -> None:
    await self.issue(session, company, user, company_settings())
    outbound = minimise_payload({"invoice": sent[0].payload.invoice})
    assert {k: outbound["invoice"].get(k) for k in NONE} == reference("1042", "invoice_number")

  async def test_says_null_for_a_document_that_asks_for_no_payment_without_reading_anything(
    self, session: AsyncSession, company: UUID, user: User, sent: list[Any], statements: list[str]
  ) -> None:
    row = owed(id="pf-1", invoice_number="PF-1", document_type="proforma")
    statements.clear()
    await emit_invoice_sent(session, company_id=company, user_id=user.id, invoice=row, settings=with_giro(), log=structlog.get_logger())
    assert statements == []
    assert sent[0].payload.invoice == {**row, "status": "sent", **NONE}

  async def test_still_emits_when_the_reference_cannot_be_read_without_the_two_fields(
    self, session: AsyncSession, company: UUID, user: User, sent: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(invoice_sent_event, "with_payment_reference", refused_read)
    id_ = await self.issue(session, company, user, with_giro())
    [evt] = sent
    # Absent, not None: None would say the invoice has no reference.
    assert evt.payload.invoice == owed(id=id_, invoice_number="1042", status="sent")
