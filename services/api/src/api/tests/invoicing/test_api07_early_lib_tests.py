"""Ports of seven src/lib/invoices/__tests__ files whose subjects invoicing.api.01 ported early: line-amounts.test.ts
(12 cases, at head src/lib/bookkeeping/__tests__/invoice-line-amounts.test.ts),
paid-at.test.ts (2), paid-events.test.ts (6), payment-accounts.test.ts (22, at head in src/lib/cash-accounts), payment-confirmation.test.ts
(5), payment-rows.test.ts (16) and pdf-filename.test.ts (10). payment-qr.test.ts and pdf-render-helpers.test.ts have
files of their own (test_payment_qr.py, test_pdf_render_helpers.py).

line-amounts' buildInvoiceWriteData cases run against the migrated database as test_build_invoice_write.py does. The
event bus the TS mocked is api.events.bus's, its emit patched the same way.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from api.events.bus import event_bus
from api.invoices.line_amounts import compute_line_amounts, compute_line_net, compute_line_vat, has_line_discount
from api.invoices.paid_events import emit_invoice_paid_if_settled, emit_supplier_invoice_paid_if_settled, paid_at_from_date
from api.invoices.payment_accounts import (
  InvoicePaymentAccountMissingError,
  assert_invoice_payment_account_for_render,
  company_with_invoice_payment_account,
  describe_missing_invoice_payment_account,
  has_required_invoice_payment_account,
  has_usable_invoice_payment_account,
  invoice_requires_payment_account,
  is_invoice_payment_account_currency,
  printed_legacy_sek_account,
  resolve_invoice_payment_account,
  summarize_invoice_payment_account,
)
from api.invoices.payment_confirmation import is_payment_confirmation_eligible
from api.invoices.payment_rows import (
  INVOICE_PAYMENT_ROW_LIMIT,
  InvoicePaymentRow,
  build_invoice_payment_rows,
  format_iban_for_display,
  format_swish_for_display,
  invoice_autogiro_payer_number,
  prints_payable_row,
)
from api.invoices.pdf_filename import invoice_pdf_filename, payment_confirmation_pdf_filename
from api.invoices.rot_rut_rules import compute_deduction
from api.models.user import User
from api.tests.fixtures.accounted_rows import make_invoice, make_supplier_invoice
from api.tests.invoicing.test_build_invoice_write import BASE_HEADER, build, make_customer, ok
from sqlalchemy.ext.asyncio import AsyncSession

# ── invoice-line-amounts.test.ts ────────────────────────────────────────────────────────────────────────────────────────


def amounts(quantity: Any, unit_price: Any, discount: Any = None) -> dict[str, float]:
  result = compute_line_amounts(quantity, unit_price, discount)
  return {"gross": result.gross, "discount": result.discount, "net": result.net}


class TestComputeLineAmounts:
  def test_rounds_qty_times_price_to_ore_when_no_discount_applies(self) -> None:
    # A three-decimal unit price used to store 99.999 as the line net.
    assert amounts(3, 33.333) == {"gross": 100, "discount": 0, "net": 100}
    assert amounts(7, 14.285) == {"gross": 100, "discount": 0, "net": 100}
    assert amounts(2, 100, None) == {"gross": 200, "discount": 0, "net": 200}
    assert amounts(2, 100, 0) == {"gross": 200, "discount": 0, "net": 200}

  def test_computes_discount_and_net_in_exact_ore_arithmetic(self) -> None:
    assert amounts(2, 100, 10) == {"gross": 200, "discount": 20, "net": 180}
    # 1 * 99.99 at 33%: gross 99.99, discount round(32.9967) = 33.00, net 66.99.
    assert amounts(1, 99.99, 33) == {"gross": 99.99, "discount": 33, "net": 66.99}
    # gross - discount is always exact: net + discount reconstructs gross.
    result = compute_line_amounts(7, 123.45, 12.5)
    assert result.net + result.discount == pytest.approx(result.gross, abs=0.5e-10)

  def test_handles_a_100_percent_discount_as_a_zero_net_line(self) -> None:
    assert amounts(4, 250, 100) == {"gross": 1000, "discount": 1000, "net": 0}
    assert compute_line_net(4, 250, 100) == 0

  def test_has_line_discount_treats_null_undefined_0_as_no_discount(self) -> None:
    assert has_line_discount(None) is False
    assert has_line_discount(0) is False
    assert has_line_discount(0.5) is True


class TestComputeLineVat:
  def test_rounds_an_exact_half_ore_up_crm_1343(self) -> None:
    # 5713 st x 0,10 kr = 571,30 kr; 25 % of it is exactly 142,825 kr, 14282.499999999998 öre in doubles.
    net = compute_line_net(5713, 0.1)
    assert net == 571.3
    assert compute_line_vat(net, 25) == 142.83
    assert compute_line_vat(38.98, 25) == 9.75
    assert compute_line_vat(66.82, 25) == 16.71

  def test_computes_ordinary_lines_at_every_swedish_rate(self) -> None:
    cases = [(10000, 25, 2500), (100, 12, 12), (99.99, 6, 6), (99.99, 25, 25), (1500, 0, 0), (0, 25, 0)]
    assert [compute_line_vat(net, rate) for net, rate, _ in cases] == [vat for *_, vat in cases]

  @pytest.mark.parametrize("rate", [6, 12, 25])
  def test_equals_exact_integer_ore_arithmetic_half_up_for_every_net_up_to_2_000_kr(self, rate: int) -> None:
    wrong = [ore for ore in range(1, 200_001) if compute_line_vat(ore / 100, rate) != (ore * rate + 50) // 100 / 100]
    assert wrong == []


class TestComputeDeductionWithALineDiscount:
  def test_deducts_on_the_net_line_total_what_the_customer_pays(self) -> None:
    # 10 tim * 1000 = 10 000, 10% rabatt -> 9 000 net, incl VAT 11 250, ROT 30% = 3 375 (vs 3 750 undiscounted).
    assert compute_deduction({"unit_price": 1000, "quantity": 10, "discount_percent": 10, "deduction_type": "rot", "vat_rate": 25}) == 3375
    assert compute_deduction({"unit_price": 1000, "quantity": 10, "deduction_type": "rot", "vat_rate": 25}) == 3750


class TestComputeDeductionOnAHalfOreVatLine:
  def test_bases_the_deduction_on_the_line_vat_the_invoice_stores(self) -> None:
    # 2,30 kr at 25 % is exactly 0,575 kr VAT, stored as 0,58: the RUT base is 2,88 incl. VAT and half of it is 1,44.
    assert compute_line_vat(2.3, 25) == 0.58
    assert compute_deduction({"unit_price": 2.3, "quantity": 1, "deduction_type": "rut", "vat_rate": 25}) == 1.44


@pytest.mark.asyncio
class TestBuildInvoiceWriteDataWithPerLineDiscountAndInvoiceMarking:
  async def test_stores_net_line_totals_vat_on_the_net_and_the_discount_on_the_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    items = [
      {"description": "Konsult", "quantity": 10, "unit": "tim", "unit_price": 1000, "vat_rate": 25, "discount_percent": 10},
      {"description": "Resa", "quantity": 1, "unit": "st", "unit_price": 500, "vat_rate": 25},
    ]
    result = ok(await build(session, company, user, make_customer(customer_type="swedish_business"), {**BASE_HEADER, "items": items}))
    # 10 000 - 10% = 9 000 net + 500 undiscounted.
    assert (result.invoice_fields["subtotal"], result.invoice_fields["vat_amount"], result.invoice_fields["total"]) == (9500, 2375, 11875)
    first, second = result.items
    assert (first["discount_percent"], first["line_total"], first["vat_amount"], first["unit_price"]) == (10, 9000, 2250, 1000)
    assert (second["discount_percent"], second["line_total"]) == (0, 500)

  async def test_maps_invoice_marking_to_a_concrete_trimmed_value_null_when_absent_or_blank(self, session: AsyncSession, company: UUID, user: User) -> None:
    customer = make_customer(customer_type="swedish_business")
    items = [{"description": "Konsult", "quantity": 1, "unit": "tim", "unit_price": 100, "vat_rate": 25}]
    with_marking = ok(await build(session, company, user, customer, {**BASE_HEADER, "invoice_marking": "  KST 4711  ", "items": items}))
    assert with_marking.invoice_fields["invoice_marking"] == "KST 4711"
    # Absent/blank input produces an explicit null, so a draft edit that cleared the field writes NULL.
    without_marking = ok(await build(session, company, user, customer, {**BASE_HEADER, "invoice_marking": "   ", "items": items}))
    assert "invoice_marking" in without_marking.invoice_fields
    assert without_marking.invoice_fields["invoice_marking"] is None

  async def test_computes_the_rot_deduction_on_the_discounted_line_total(self, session: AsyncSession, company: UUID, user: User) -> None:
    item = {
      "description": "Renovering arbete",
      "quantity": 10,
      "unit": "tim",
      "unit_price": 1000,
      "vat_rate": 25,
      "discount_percent": 10,
      "deduction_type": "rot",
      "work_type": "BYGG",
      "labor_hours": 10,
    }
    input_ = {**BASE_HEADER, "deduction_personnummer": "199001019802", "deduction_housing_designation": "Testbrand 1:1", "items": [item]}
    result = ok(await build(session, company, user, make_customer(customer_type="individual"), input_))
    # Net 9 000 excl VAT -> 11 250 incl VAT -> ROT 30% = 3 375.
    assert result.items[0]["deduction_amount"] == 3375
    assert result.invoice_fields["deduction_total"] == 3375


# ── paid-at.test.ts ─────────────────────────────────────────────────────────────────────────────────────────────


class TestPaidAtFromDate:
  def test_anchors_date_only_payments_at_utc_noon(self) -> None:
    assert paid_at_from_date("2026-05-12") == "2026-05-12T12:00:00Z"

  @pytest.mark.parametrize("time_zone", ["America/New_York", "Europe/Stockholm", "UTC"])
  def test_renders_the_original_payment_date_in(self, time_zone: str) -> None:
    paid_at = datetime.fromisoformat(paid_at_from_date("2026-05-12")).astimezone(UTC)
    assert paid_at.astimezone(ZoneInfo(time_zone)).date().isoformat() == "2026-05-12"


# ── paid-events.test.ts ─────────────────────────────────────────────────────────────────────────────────────────


class EmitMock:
  """vi.fn() for eventBus.emit: records each event and raises `error` when set."""

  def __init__(self) -> None:
    self.calls: list[Any] = []
    self.error: Exception | None = None

  async def __call__(self, event: Any, *args: Any, **kwargs: Any) -> None:
    self.calls.append(event)
    if self.error is not None:
      raise self.error


@pytest.fixture
def emit(monkeypatch: pytest.MonkeyPatch) -> EmitMock:
  mock = EmitMock()
  monkeypatch.setattr(event_bus, "emit", mock)
  return mock


SESSION: Any = object()


def payload(event: Any) -> dict[str, Any]:
  return {"type": event.type, **event.payload.model_dump(by_alias=True)}


@pytest.mark.asyncio
class TestEmitInvoicePaidIfSettled:
  invoice = make_invoice(id="inv-1", status="paid", remaining_amount=0, paid_amount=1250)

  async def test_emits_invoice_paid_once_with_the_existing_payload_shape_when_the_write_set_paid(self, emit: EmitMock) -> None:
    params = {"newStatus": "paid", "invoice": self.invoice, "paymentAmount": 1250, "paymentDate": "2026-09-30", "userId": "user-1", "companyId": "company-1"}
    assert await emit_invoice_paid_if_settled(SESSION, params) == "emitted"
    assert len(emit.calls) == 1
    event = payload(emit.calls[0])
    assert event["type"] == "invoice.paid"
    assert (event["invoice"]["id"], event["paymentAmount"], event["paymentDate"], event["userId"], event["companyId"]) == (
      "inv-1",
      1250,
      "2026-09-30",
      "user-1",
      "company-1",
    )

  async def test_emits_nothing_for_a_partial_payment_money_is_still_owed(self, emit: EmitMock) -> None:
    params = {
      "newStatus": "partially_paid",
      "invoice": {**self.invoice, "status": "partially_paid"},
      "paymentAmount": 500,
      "paymentDate": "2026-09-30",
      "userId": "user-1",
      "companyId": "company-1",
    }
    assert await emit_invoice_paid_if_settled(SESSION, params) == "not_fully_paid"
    assert emit.calls == []

  async def test_reports_emit_failed_instead_of_throwing_the_payment_has_already_committed(self, emit: EmitMock) -> None:
    emit.error = RuntimeError("bus down")
    params = {"newStatus": "paid", "invoice": self.invoice, "paymentAmount": 1250, "paymentDate": "2026-09-30", "userId": "user-1", "companyId": "company-1"}
    assert await emit_invoice_paid_if_settled(SESSION, params) == "emit_failed"


@pytest.mark.asyncio
class TestEmitSupplierInvoicePaidIfSettled:
  supplier_invoice = make_supplier_invoice(id="si-1", status="paid", remaining_amount=0)

  async def test_emits_supplier_invoice_paid_once_with_the_existing_payload_shape_when_the_write_set_paid(self, emit: EmitMock) -> None:
    params = {"newStatus": "paid", "supplierInvoice": self.supplier_invoice, "paymentAmount": 1000, "userId": "user-1", "companyId": "company-1"}
    assert await emit_supplier_invoice_paid_if_settled(SESSION, params) == "emitted"
    assert len(emit.calls) == 1
    event = payload(emit.calls[0])
    assert event["type"] == "supplier_invoice.paid"
    assert (event["supplierInvoice"]["id"], event["paymentAmount"], event["userId"], event["companyId"]) == ("si-1", 1000, "user-1", "company-1")

  async def test_emits_nothing_for_a_partial_payment(self, emit: EmitMock) -> None:
    params = {
      "newStatus": "partially_paid",
      "supplierInvoice": {**self.supplier_invoice, "status": "partially_paid"},
      "paymentAmount": 400,
      "userId": "user-1",
      "companyId": "company-1",
    }
    assert await emit_supplier_invoice_paid_if_settled(SESSION, params) == "not_fully_paid"
    assert emit.calls == []

  async def test_reports_emit_failed_instead_of_throwing(self, emit: EmitMock) -> None:
    emit.error = RuntimeError("bus down")
    params = {"newStatus": "paid", "supplierInvoice": self.supplier_invoice, "paymentAmount": 1000, "userId": "user-1", "companyId": "company-1"}
    assert await emit_supplier_invoice_paid_if_settled(SESSION, params) == "emit_failed"


# ── payment-accounts.test.ts ────────────────────────────────────────────────────────────────────────────────────


def company(**overrides: Any) -> dict[str, Any]:
  return {
    "bank_name": "Legacy bank",
    "clearing_number": "1234",
    "account_number": "1234567",
    "bankgiro": "123-4567",
    "plusgiro": None,
    "swish": None,
    "iban": "SE0011111111111111111111",
    "bic": "LEGASESS",
    **overrides,
  }


def account(**overrides: Any) -> dict[str, Any]:
  return {
    "bank_name": None,
    "clearing_number": None,
    "account_number": None,
    "bankgiro": None,
    "plusgiro": None,
    "swish": None,
    "iban": None,
    "bic": None,
    **overrides,
  }


EMPTY_DETAILS = {"clearing_number": None, "account_number": None, "bankgiro": None, "plusgiro": None, "swish": None, "iban": None}


class TestInvoicePaymentAccounts:
  def test_uses_legacy_payment_details_for_sek_only(self) -> None:
    settings = company()
    assert resolve_invoice_payment_account(settings, "SEK")["iban"] == "SE0011111111111111111111"  # type: ignore[index]
    assert resolve_invoice_payment_account(settings, "EUR") is None

  def test_selects_the_account_matching_the_invoice_currency(self) -> None:
    settings = company(invoice_payment_accounts={"EUR": account(bank_name="EUR bank", iban="SE0022222222222222222222", bic="EURRSESS")})
    rendered = company_with_invoice_payment_account(settings, "EUR")
    assert (rendered["bank_name"], rendered["iban"], rendered["bankgiro"]) == ("EUR bank", "SE0022222222222222222222", None)

  def test_clears_legacy_sek_details_when_a_foreign_account_is_missing(self) -> None:
    rendered = company_with_invoice_payment_account(company(), "EUR")
    assert (rendered["iban"], rendered["bankgiro"]) == (None, None)

  def test_requires_an_iban_for_a_foreign_currency_payment_account(self) -> None:
    without_iban = resolve_invoice_payment_account(
      company(invoice_payment_accounts={"EUR": account(bank_name="EUR bank", clearing_number="1234", account_number="1234567")}), "EUR"
    )
    assert has_usable_invoice_payment_account(without_iban, "EUR") is False

  def test_accepts_a_usd_account_identified_by_routing_number_account_number_and_bic_without_an_iban(self) -> None:
    # A Wise US receiving account has no IBAN; pasting another currency's IBAN printed on the invoice and misrouted.
    usd_account = account(bank_name="Wise US Inc", bic="TRWIUS35XXX", bank_code="084009519", foreign_account_number="9600001234567890")
    usd = resolve_invoice_payment_account(company(invoice_payment_accounts={"USD": usd_account}), "USD")
    assert has_usable_invoice_payment_account(usd, "USD") is True
    assert (usd["bank_code"], usd["foreign_account_number"]) == ("084009519", "9600001234567890")  # type: ignore[index]

    rendered = company_with_invoice_payment_account(company(invoice_payment_accounts={"USD": usd_account}), "USD")
    assert (rendered["iban"], rendered["bank_code"], rendered["foreign_account_number"]) == (None, "084009519", "9600001234567890")

  def test_still_requires_an_iban_for_a_non_iban_currency_account_that_lacks_the_routing_triple(self) -> None:
    partial = resolve_invoice_payment_account(
      company(invoice_payment_accounts={"GBP": account(bank_name="UK bank", bank_code="12-34-56", foreign_account_number="12345678")}), "GBP"
    )
    # Sort code + account number but no BIC: not payable from abroad.
    assert has_usable_invoice_payment_account(partial, "GBP") is False

  def test_does_not_accept_the_routing_triple_for_an_iban_currency(self) -> None:
    eur = resolve_invoice_payment_account(
      company(invoice_payment_accounts={"EUR": account(bank_name="EUR bank", bic="DEUTDEFF", bank_code="37040044", foreign_account_number="0532013000")}),
      "EUR",
    )
    assert has_usable_invoice_payment_account(eur, "EUR") is False

  def test_blocks_payable_rendering_in_every_currency_without_a_usable_account(self) -> None:
    empty_settings = company(**EMPTY_DETAILS)
    with pytest.raises(InvoicePaymentAccountMissingError):
      assert_invoice_payment_account_for_render(company(), "EUR")
    with pytest.raises(InvoicePaymentAccountMissingError):
      assert_invoice_payment_account_for_render(empty_settings, "SEK")
    assert_invoice_payment_account_for_render(company(), "SEK")

  def test_requires_payment_accounts_only_for_payable_invoice_documents(self) -> None:
    assert invoice_requires_payment_account(make_invoice()) is True
    assert invoice_requires_payment_account(make_invoice(credited_invoice_id="invoice-original")) is False
    assert invoice_requires_payment_account(make_invoice(total=-500)) is False
    for document_type in ("delivery_note", "proforma", "quote"):
      assert invoice_requires_payment_account(make_invoice(document_type=document_type)) is False

  def test_accepts_non_payable_documents_without_an_account(self) -> None:
    empty_settings = company(**EMPTY_DETAILS)
    assert has_required_invoice_payment_account(empty_settings, make_invoice(document_type="proforma")) is True
    assert has_required_invoice_payment_account(empty_settings, make_invoice(document_type="quote")) is True
    assert has_required_invoice_payment_account(empty_settings, make_invoice()) is False


class TestDescribeMissingInvoicePaymentAccount:
  def test_sek_names_the_domestic_options_and_never_talks_about_currency_accounts(self) -> None:
    texts = describe_missing_invoice_payment_account("SEK")
    sv, en = texts["sv"], texts["en"]
    for word in ("bankgiro", "plusgiro", "Swish", "Inställningar → Försäljning → Fakturor"):
      assert word in sv
    assert "valuta" not in sv.lower()
    assert "IBAN" not in sv
    assert "bankgiro" in en
    assert "Settings → Sales → Invoices" in en
    assert "currency" not in en.lower()

  def test_eur_asks_for_an_iban_account_in_that_currency(self) -> None:
    texts = describe_missing_invoice_payment_account("EUR")
    sv, en = texts["sv"], texts["en"]
    assert "EUR" in sv and "IBAN" in sv and "Inställningar → Försäljning → Fakturor" in sv
    assert "routing number" not in sv
    assert "EUR" in en and "IBAN" in en

  def test_eur_says_a_sek_account_with_an_iban_will_do_and_names_the_setting_that_picks_it_crm_1273(self) -> None:
    message = describe_missing_invoice_payment_account("EUR")
    sv, en = message["sv"], message["en"]
    # Not "a payment account for EUR": that read as an account in EUR.
    assert "betalningskonto för EUR" not in sv
    assert "konto i SEK" in sv and "Lägg till valuta" in sv and "Standard EUR" in sv
    assert "SEK account" in en and "Add currency" in en and "Default EUR" in en

  def test_usd_gbp_also_offers_the_non_iban_routing_path(self) -> None:
    assert "routing number" in describe_missing_invoice_payment_account("USD")["sv"]
    assert "sort code" in describe_missing_invoice_payment_account("GBP")["sv"]
    assert "sort code" in describe_missing_invoice_payment_account("GBP")["en"]

  def test_is_invoice_payment_account_currency_guards_the_details_field(self) -> None:
    assert is_invoice_payment_account_currency("SEK") is True
    assert is_invoice_payment_account_currency("NOK") is True
    assert is_invoice_payment_account_currency("JPY") is False
    assert is_invoice_payment_account_currency(None) is False
    assert is_invoice_payment_account_currency(42) is False


FROZEN = {
  "bank_name": "Sparbanken",
  "clearing_number": None,
  "account_number": None,
  "bankgiro": "5050-1055",
  "plusgiro": None,
  "swish": None,
  "iban": None,
  "bic": None,
  "bank_code": None,
  "foreign_account_number": None,
}


class TestPerInvoicePayeeOverride:
  def test_the_invoices_frozen_payee_wins_over_the_company_account_for_the_currency(self) -> None:
    settings = company(invoice_payment_accounts={"SEK": {**FROZEN, "bank_name": "Huvudbanken", "bankgiro": "991-2346"}})
    assert resolve_invoice_payment_account(settings, "SEK", FROZEN)["bankgiro"] == "5050-1055"  # type: ignore[index]
    assert resolve_invoice_payment_account(settings, "SEK", None)["bankgiro"] == "991-2346"  # type: ignore[index]
    rendered = company_with_invoice_payment_account(settings, "SEK", FROZEN)
    assert (rendered["bank_name"], rendered["iban"]) == ("Sparbanken", None)

  def test_the_send_gate_reads_the_frozen_payee_from_the_invoice_row(self) -> None:
    settings = company(**EMPTY_DETAILS)
    invoice = make_invoice(currency="SEK", document_type="invoice", credited_invoice_id=None)
    assert has_required_invoice_payment_account(settings, invoice) is False
    assert has_required_invoice_payment_account(settings, {**invoice, "payment_details": FROZEN}) is True
    # A frozen bankgiro-only payee is not enough for a EUR invoice.
    assert has_required_invoice_payment_account(settings, {**invoice, "currency": "EUR", "payment_details": FROZEN}) is False


class TestSummarizeInvoicePaymentAccount:
  def test_lists_the_printable_identifiers_in_invoice_order(self) -> None:
    summary = summarize_invoice_payment_account(
      {
        "bank_name": "SEB",
        "clearing_number": "5000",
        "account_number": "1234567",
        "bankgiro": "5317-5048",
        "plusgiro": None,
        "swish": "1235955695",
        "iban": "SE4550000000058398257466",
        "bic": "ESSESESS",
        "bank_code": None,
        "foreign_account_number": None,
      }
    )
    assert summary == "BG 5317-5048 · 5000-1234567 · Swish 1235955695 · IBAN SE45 5000 0000 0583 9825 7466"

  def test_falls_back_to_the_routing_pair_only_without_an_iban_and_is_empty_for_nothing(self) -> None:
    base = {**FROZEN, "bank_name": None, "bankgiro": None, "bic": "CHASUS33", "bank_code": "021000021", "foreign_account_number": "123456789"}
    assert summarize_invoice_payment_account(base) == "021000021 123456789"
    assert summarize_invoice_payment_account({**base, "iban": "GB33BUKB20201555555555"}) == "IBAN GB33 BUKB 2020 1555 5555 55"
    assert summarize_invoice_payment_account({**base, "bank_code": None, "foreign_account_number": None, "bic": None}) == ""
    assert summarize_invoice_payment_account(None) == ""


class TestPrintedLegacySekAccount:
  def test_returns_the_company_profile_details_when_no_sek_entry_is_saved(self) -> None:
    printed = printed_legacy_sek_account(company(invoice_payment_accounts={}))
    assert printed == resolve_invoice_payment_account(company(invoice_payment_accounts={}), "SEK")
    assert printed["bankgiro"] == "123-4567"  # type: ignore[index]

  def test_is_null_once_a_sek_entry_exists_since_the_entry_prints_instead_of_the_profile(self) -> None:
    entry = {**FROZEN, "bank_name": "Acct", "bankgiro": "5050-1234"}
    assert printed_legacy_sek_account(company(invoice_payment_accounts={"SEK": entry})) is None

  def test_is_null_when_the_profile_details_cannot_be_paid_to(self) -> None:
    assert printed_legacy_sek_account(company(invoice_payment_accounts={}, **EMPTY_DETAILS)) is None
    assert printed_legacy_sek_account(company(invoice_payment_accounts={}, **{**EMPTY_DETAILS, "clearing_number": "1234"})) is None


# ── payment-confirmation.test.ts ────────────────────────────────────────────────────────────────────────────────


class TestIsPaymentConfirmationEligible:
  def test_accepts_a_fully_paid_faktura(self) -> None:
    assert is_payment_confirmation_eligible(make_invoice(status="paid")) is True

  @pytest.mark.parametrize("status", ["draft", "sent", "overdue", "partially_paid", "cancelled", "credited"])
  def test_refuses_status(self, status: str) -> None:
    assert is_payment_confirmation_eligible(make_invoice(status=status)) is False

  def test_refuses_credit_notes_even_when_marked_paid(self) -> None:
    assert is_payment_confirmation_eligible(make_invoice(status="paid", credited_invoice_id="orig")) is False

  def test_refuses_a_credit_note_an_import_left_paid_without_a_link(self) -> None:
    assert is_payment_confirmation_eligible(make_invoice(status="paid", total=-500)) is False

  @pytest.mark.parametrize("document_type", ["proforma", "delivery_note"])
  def test_refuses_document_type(self, document_type: str) -> None:
    assert is_payment_confirmation_eligible(make_invoice(status="paid", document_type=document_type)) is False

  def test_treats_a_missing_document_type_as_a_regular_invoice(self) -> None:
    assert is_payment_confirmation_eligible({"status": "paid", "credited_invoice_id": None, "document_type": None}) is True


# ── payment-rows.test.ts ────────────────────────────────────────────────────────────────────────────────────────

NONE: dict[str, Any] = {
  "bank_name": None,
  "clearing_number": None,
  "account_number": None,
  "bankgiro": None,
  "plusgiro": None,
  "swish": None,
  "iban": None,
  "bic": None,
  "bank_code": None,
  "foreign_account_number": None,
  "invoice_show_bankgiro": True,
  "invoice_show_plusgiro": True,
  "invoice_show_swish": True,
  "invoice_show_ocr": True,
}


def rows(company_: dict[str, Any], invoice: dict[str, Any] | None = None, lang: str = "sv") -> list[InvoicePaymentRow]:
  return build_invoice_payment_rows(
    company={**NONE, **company_},
    invoice={"invoice_number": "1042", "currency": "SEK", "payment_link_url": None, **(invoice or {})},
    lang=lang,  # type: ignore[arg-type]
  )


def keys(rows_: list[InvoicePaymentRow]) -> list[str]:
  return [row.key for row in rows_]


def as_dict(row: InvoicePaymentRow) -> dict[str, Any]:
  """toEqual's view of the row: an undefined emphasis is no key."""
  out: dict[str, Any] = {"key": row.key, "label": row.label, "value": row.value}
  if row.emphasis is not None:
    out["emphasis"] = row.emphasis
  return out


class TestBuildInvoicePaymentRowsOrderAndContent:
  def test_lists_the_methods_in_the_fixed_priority_order_then_the_reference(self) -> None:
    list_ = rows(
      {
        "bankgiro": "5050-1055",
        "plusgiro": "123456-6",
        "bank_name": "SEB",
        "clearing_number": "5000",
        "account_number": "1234567",
        "swish": "1234567890",
        "iban": "SE4550000000058398257466",
      },
      {"payment_link_url": "https://pay.example.test/x"},
    )
    assert keys(list_) == ["bankgiro", "plusgiro", "bank_account", "swish", "iban", "payment_link", "ocr"]

  def test_merges_bank_clearing_and_account_number_into_one_bankkonto_row(self) -> None:
    list_ = rows({"bank_name": "Handelsbanken", "clearing_number": "6123", "account_number": "456789012"})
    assert as_dict(list_[0]) == {"key": "bank_account", "label": "Bankkonto:", "value": "Handelsbanken, 6123-456789012"}

  def test_prints_the_account_only_when_both_clearing_and_account_number_are_set(self) -> None:
    assert keys(rows({"bank_name": "SEB", "clearing_number": "5000"})) == ["message"]
    assert keys(rows({"account_number": "1234567"})) == ["message"]
    assert rows({"clearing_number": "5000", "account_number": "1234567"})[0].value == "5000-1234567"

  def test_prints_a_foreign_account_number_in_the_account_row_with_the_routing_label_of_the_currency(self) -> None:
    usd = rows({"bank_name": "Chase", "foreign_account_number": "000123456789", "bic": "CHASUS33", "bank_code": "021000021"}, {"currency": "USD"}, "en")
    assert [f"{row.label} {row.value}" for row in usd] == [
      "Bank account: Chase, 000123456789",
      "BIC/SWIFT: CHASUS33",
      "Routing number (ABA): 021000021",
      "Reference: 1042",
    ]
    gbp = rows({"bank_code": "401276"}, {"currency": "GBP"})[0]
    assert (gbp.key, gbp.label) == ("sort_code", "Sort code:")
    eur = rows({"bank_code": "12345"}, {"currency": "EUR"})[0]
    assert (eur.key, eur.label) == ("bank_code", "Bankkod:")

  def test_leaves_out_a_giro_or_swish_number_the_company_hides(self) -> None:
    list_ = rows({"bankgiro": "5050-1055", "plusgiro": "123456-6", "swish": "1234567890", "invoice_show_bankgiro": False, "invoice_show_swish": False})
    assert keys(list_) == ["plusgiro", "ocr"]

  def test_keeps_swish_off_unless_the_company_shows_it_the_setting_defaults_off(self) -> None:
    assert keys(rows({"swish": "1234567890", "invoice_show_swish": None})) == ["message"]


class TestBuildInvoicePaymentRowsExactlyOneReferenceRow:
  def test_is_the_ocr_reference_when_a_giro_prints_on_a_swedish_invoice(self) -> None:
    assert as_dict(rows({"bankgiro": "5050-1055"})[-1]) == {"key": "ocr", "label": "OCR/Referens:", "value": "10421", "emphasis": True}

  def test_is_meddelande_with_the_invoice_number_when_no_giro_prints(self) -> None:
    assert as_dict(rows({"iban": "SE4550000000058398257466"})[-1]) == {"key": "message", "label": "Meddelande:", "value": "1042", "emphasis": True}
    # A stored but hidden bankgiro does not count: no OCR without a giro to pay it to.
    assert rows({"bankgiro": "5050-1055", "invoice_show_bankgiro": False})[-1].key == "message"

  def test_prints_the_ocr_with_bankgirots_length_digit_when_the_company_switched_it_on(self) -> None:
    on = rows({"bankgiro": "5050-1055", "invoice_ocr_length_digit": True})[-1]
    assert as_dict(on) == {"key": "ocr", "label": "OCR/Referens:", "value": "104265", "emphasis": True}
    assert rows({"bankgiro": "5050-1055", "invoice_ocr_length_digit": False})[-1].value == "10421"

  def test_is_meddelande_when_the_company_switched_the_ocr_row_off(self) -> None:
    assert rows({"bankgiro": "5050-1055", "invoice_show_ocr": False})[-1].key == "message"

  def test_is_reference_invoice_number_on_an_english_invoice_never_an_ocr(self) -> None:
    assert as_dict(rows({"bankgiro": "5050-1055"}, {}, "en")[-1]) == {"key": "message", "label": "Reference:", "value": "1042", "emphasis": True}

  def test_shows_a_dash_on_an_unnumbered_draft(self) -> None:
    assert rows({"bankgiro": "5050-1055"}, {"invoice_number": None})[-1].value == "-"
    assert rows({}, {"invoice_number": None})[-1].value == "-"

  def test_appears_once_whatever_prints(self) -> None:
    assert len([row for row in rows({"bankgiro": "5050-1055", "plusgiro": "123456-6"}) if row.emphasis]) == 1


class TestBuildInvoicePaymentRowsRowBudget:
  def test_prints_at_most_the_limit_dropping_the_lowest_priority_methods_and_keeping_the_reference(self) -> None:
    list_ = rows(
      {
        "bankgiro": "5050-1055",
        "plusgiro": "123456-6",
        "bank_name": "SEB",
        "clearing_number": "5000",
        "account_number": "1234567",
        "swish": "1234567890",
        "iban": "SE4550000000058398257466",
        "bic": "ESSESESS",
        "bank_code": "12345",
      },
      {"payment_link_url": "https://pay.example.test/x"},
    )
    assert len(list_) == INVOICE_PAYMENT_ROW_LIMIT
    assert keys(list_) == ["bankgiro", "plusgiro", "bank_account", "swish", "iban", "bic", "ocr"]


class TestPaymentRowDisplayFormatting:
  def test_groups_a_business_swish_number_and_an_iban_the_way_banks_print_them(self) -> None:
    assert format_swish_for_display("1231181189") == "123 118 11 89"
    assert format_swish_for_display("0701234567") == "070-123 45 67"
    assert format_swish_for_display("12345") == "12345"
    assert format_swish_for_display(None) is None
    assert format_iban_for_display("SE4550000000058398257466") == "SE45 5000 0000 0583 9825 7466"
    assert format_iban_for_display("se45 5000 0000 0583 9825 7466") == "SE45 5000 0000 0583 9825 7466"


class TestPrintsPayableRow:
  def test_takes_an_account_a_number_or_the_payment_link_as_a_way_to_pay(self) -> None:
    assert prints_payable_row(rows({"bankgiro": "5050-1055"})) is True
    assert prints_payable_row(rows({"iban": "SE4550000000058398257466"}, {"currency": "EUR"})) is True
    # A hidden bankgiro with a link: the link alone is payable.
    assert prints_payable_row(rows({"bankgiro": "5050-1055", "invoice_show_bankgiro": False}, {"payment_link_url": "https://pay.example.test/x"})) is True

  def test_never_takes_a_bic_a_routing_row_or_the_reference_as_one(self) -> None:
    list_ = rows({"bic": "ESSESESS", "bankgiro": "5050-1055", "invoice_show_bankgiro": False})
    assert keys(list_) == ["bic", "message"]
    assert prints_payable_row(list_) is False
    assert prints_payable_row([{"key": "routing_number"}, {"key": "ocr"}, {"key": "message"}]) is False


class TestAutogiroThePayerNumberInsteadOfAWayToPay:
  COMPANY: dict[str, Any] = {
    "bankgiro": "5050-1055",
    "bank_name": "Nordea",
    "clearing_number": "3300",
    "account_number": "1234567",
    "swish": "1234567890",
  }

  def test_prints_only_the_payer_number_no_giro_account_swish_link_or_ocr_to_pay_by_hand(self) -> None:
    list_ = rows(self.COMPANY, {"autogiro_payer_number": " 556677 ", "payment_link_url": "https://pay.example.test/x"})
    assert [as_dict(row) for row in list_] == [{"key": "autogiro", "label": "Betalarnummer:", "value": "556677", "emphasis": True}]

  def test_labels_it_in_english_on_an_english_invoice(self) -> None:
    list_ = rows(self.COMPANY, {"autogiro_payer_number": "556677"}, "en")
    assert [as_dict(row) for row in list_] == [{"key": "autogiro", "label": "Payer number:", "value": "556677", "emphasis": True}]

  def test_counts_as_payable_so_the_send_check_does_not_ask_for_a_payee(self) -> None:
    assert prints_payable_row(rows({}, {"autogiro_payer_number": "556677"})) is True

  def test_leaves_an_invoice_without_a_payer_number_exactly_as_before(self) -> None:
    before = rows(self.COMPANY)
    assert rows(self.COMPANY, {"autogiro_payer_number": None}) == before
    assert rows(self.COMPANY, {"autogiro_payer_number": "  "}) == before
    assert keys(before) == ["bankgiro", "bank_account", "swish", "ocr"]

  def test_reads_the_payer_number_trimmed_none_when_there_is_none(self) -> None:
    assert invoice_autogiro_payer_number({"autogiro_payer_number": " 42 "}) == "42"
    assert invoice_autogiro_payer_number({"autogiro_payer_number": ""}) is None
    assert invoice_autogiro_payer_number({}) is None


# ── pdf-filename.test.ts ────────────────────────────────────────────────────────────────────────────────────────


class TestInvoicePdfFilename:
  def test_includes_company_customer_document_type_number_and_invoice_date(self) -> None:
    filename = invoice_pdf_filename(company_name="Exempelbolaget", customer_name="Kund AB", invoice_number="2621", invoice_date="2026-07-21")
    assert filename == "Exempelbolaget x Kund AB Faktura nr 2621 20260721.pdf"

  def test_uses_the_correct_label_for_credit_notes_and_other_document_types(self) -> None:
    base: dict[str, Any] = {"company_name": "Exempelbolaget", "customer_name": "Kund AB", "invoice_number": "42", "invoice_date": "2026-07-21"}
    assert "Kreditfaktura nr 42" in invoice_pdf_filename(**base, is_credit_note=True)
    assert "Proformafaktura nr 42" in invoice_pdf_filename(**base, document_type="proforma")
    assert "Följesedel nr 42" in invoice_pdf_filename(**base, document_type="delivery_note")

  def test_labels_a_quote_offert_with_its_of_number(self) -> None:
    filename = invoice_pdf_filename(
      company_name="Exempelbolaget", customer_name="Kund AB", invoice_number="OF-001", invoice_date="2026-09-02", document_type="quote"
    )
    assert filename == "Exempelbolaget x Kund AB Offert nr OF-001 20260902.pdf"

  def test_keeps_drafts_identifiable_without_inventing_an_invoice_number(self) -> None:
    filename = invoice_pdf_filename(
      company_name="Exempelbolaget", customer_name="Kund AB", invoice_id="bbbbbbbb-1111-2222-3333-cccccccccccc", invoice_date="2026-07-21"
    )
    assert filename == "Exempelbolaget x Kund AB Faktura utkast-bbbbbbbb 20260721.pdf"

  def test_removes_characters_that_are_unsafe_in_cross_platform_filenames(self) -> None:
    filename = invoice_pdf_filename(
      company_name="Exempelbolaget / Sverige", customer_name='Kund: "Nord" * AB', invoice_number="../26/21", invoice_date="2026-07-21"
    )
    assert filename == "Exempelbolaget Sverige x Kund Nord AB Faktura nr .. 26 21 20260721.pdf"

  def test_falls_back_when_company_and_customer_names_are_empty(self) -> None:
    assert invoice_pdf_filename(company_name=" ", customer_name=None, invoice_number="2621", invoice_date="2026-07-21") == (
      "Företag x Kund Faktura nr 2621 20260721.pdf"
    )

  def test_keeps_multibyte_filenames_within_common_filesystem_byte_limits(self) -> None:
    filename = invoice_pdf_filename(company_name="🚀" * 60, customer_name="漢" * 60, invoice_number="2621", invoice_date="2026-07-21")
    assert len(filename.encode("utf-8")) <= 255
    assert filename.endswith("Faktura nr 2621 20260721.pdf")


class TestPaymentConfirmationPdfFilename:
  def test_names_the_file_after_the_invoice_number(self) -> None:
    assert payment_confirmation_pdf_filename("2621") == "Betalningsbekraftelse-2621.pdf"

  def test_sanitizes_unsafe_characters_and_spaces_in_the_number(self) -> None:
    assert payment_confirmation_pdf_filename("F 2026/0042") == "Betalningsbekraftelse-F-2026-0042.pdf"

  def test_falls_back_when_the_number_is_missing(self) -> None:
    assert payment_confirmation_pdf_filename(None) == "Betalningsbekraftelse-okand.pdf"
