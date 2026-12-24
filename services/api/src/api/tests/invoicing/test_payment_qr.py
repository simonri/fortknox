"""Port of src/lib/invoices/__tests__/payment-qr.test.ts (40 cases): ONE payment QR code per invoice
(api.invoices.payment_qr, ported early by invoicing.api.01), which code an invoice prints for each QR mode, the amount
it encodes, and the stable reason code when it prints none. Pure: the purchasing luhn and VAT country helpers are the
conftest's owner fakes while they are stubs.
"""

import json
from decimal import Decimal
from typing import Any

import pytest
from api.invoices.bank_payment_qr import build_bank_payment_qr_payload
from api.invoices.payment_qr import (
  INVOICE_QR_CAPTIONS,
  ResolvedInvoicePaymentQr,
  describe_invoice_payment_qr,
  resolve_invoice_payment_qr,
  resolve_invoice_qr_mode,
)
from api.tests.fixtures.accounted_rows import make_company_settings, make_invoice

LINK = "https://buy.stripe.com/test_abc123"


def company(**overrides: Any) -> dict[str, Any]:
  """A company that can print every code: bankgiro, org number, Swish shown."""
  return make_company_settings(
    **{
      "company_name": "Testbolaget AB",
      "org_number": "5566778899",
      "bankgiro": "5050-1055",
      "plusgiro": None,
      "swish": "1234567890",
      "invoice_show_swish": True,
      "invoice_qr_mode": "auto",
      **overrides,
    }
  )


def invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "sent",
      "invoice_number": "10234",
      "invoice_date": "2026-10-01",
      "due_date": "2026-10-31",
      "total": 12500,
      "remaining_amount": 12500,
      **overrides,
    }
  )


BUSINESS = {"customer_type": "swedish_business"}
PRIVATE = {"customer_type": "individual"}
_UNSET: Any = object()


def resolve(
  *, invoice_: dict[str, Any] | None = None, company_: dict[str, Any] | None = None, customer: Any = _UNSET, lang: str = "sv"
) -> ResolvedInvoicePaymentQr:
  return resolve_invoice_payment_qr(
    invoice=invoice(**(invoice_ or {})),
    company=company(**(company_ or {})),
    customer=BUSINESS if customer is _UNSET else customer,
    lang=lang,
  )


def with_mode(qr_mode: str, **rest: Any) -> dict[str, Any]:
  return {**rest, "qr_mode": qr_mode}


def none(mode: str, reason: str) -> ResolvedInvoicePaymentQr:
  """toEqual({ kind: null, mode, reason })."""
  return ResolvedInvoicePaymentQr(kind=None, mode=mode, reason=reason)


def matches(qr: ResolvedInvoicePaymentQr, **expected: Any) -> None:
  """toMatchObject."""
  assert {k: getattr(qr, k) for k in expected} == expected


class TestResolveInvoiceQrMode:
  def test_takes_the_invoice_override_else_the_company_default_else_auto(self) -> None:
    assert resolve_invoice_qr_mode({"qr_mode": "swish"}, {"invoice_qr_mode": "bank_app"}) == "swish"
    assert resolve_invoice_qr_mode({"qr_mode": None}, {"invoice_qr_mode": "bank_app"}) == "bank_app"
    assert resolve_invoice_qr_mode({}, {}) == "auto"

  def test_ignores_a_value_that_is_not_a_mode(self) -> None:
    assert resolve_invoice_qr_mode({"qr_mode": "qr"}, {"invoice_qr_mode": "none"}) == "none"
    assert resolve_invoice_qr_mode({}, {"invoice_qr_mode": "all"}) == "auto"


class TestResolveInvoicePaymentQrAuto:
  def test_gives_a_private_customer_swish_when_swish_is_usable(self) -> None:
    qr = resolve(customer=PRIVATE)
    matches(qr, kind="swish", mode="auto", amount=12500, payload="C1234567890;12500.00;10234;0")
    assert qr.caption == "Skanna för att betala med Swish"

  def test_gives_a_business_with_a_printed_bankgiro_and_an_org_number_the_bank_app_code(self) -> None:
    qr = resolve()
    matches(qr, kind="bank_app", mode="auto", amount=12500)
    assert qr.payload == build_bank_payment_qr_payload(company=company(), invoice=invoice(), amount_due=12500, lang="sv")
    assert qr.caption == "Skanna med din bankapp"

  def test_falls_back_to_the_bank_app_code_for_a_private_customer_when_swish_is_hidden(self) -> None:
    assert resolve(customer=PRIVATE, company_={"invoice_show_swish": False}).kind == "bank_app"

  def test_falls_back_to_swish_for_a_business_without_a_giro_or_a_bank_account(self) -> None:
    assert resolve(company_={"bankgiro": None}).kind == "swish"

  def test_never_gives_a_company_with_only_a_bank_account_the_bank_app_code(self) -> None:
    only_bank_account = {"bankgiro": None, "swish": None, "clearing_number": "6000", "account_number": "658159712"}
    assert resolve(company_=only_bank_account) == none("auto", "bank_account_only")
    assert resolve(company_=only_bank_account, customer=PRIVATE) == none("auto", "bank_account_only")
    # Swish prints instead, for a business and a private person alike; then the payment link.
    assert resolve(company_={**only_bank_account, "swish": "1234567890"}).kind == "swish"
    assert resolve(company_={**only_bank_account, "swish": "1234567890"}, customer=PRIVATE).kind == "swish"
    matches(resolve(company_=only_bank_account, invoice_={"payment_link_url": LINK}), kind="payment_link", payload=LINK)

  def test_treats_a_missing_customer_as_a_business(self) -> None:
    assert resolve(customer=None).kind == "bank_app"

  def test_prints_none_for_eur_and_the_payment_link_when_there_is_one(self) -> None:
    assert resolve(invoice_={"currency": "EUR"}) == none("auto", "currency_not_sek")
    matches(resolve(invoice_={"currency": "EUR", "payment_link_url": LINK}), kind="payment_link", payload=LINK)

  def test_prints_none_with_the_bank_app_reason_when_no_giro_no_bank_account_no_swish_and_no_link_can_print(self) -> None:
    assert resolve(company_={"bankgiro": None, "swish": None}) == none("auto", "no_printed_giro")

  def test_reaches_the_link_last_bank_app_and_swish_win_when_they_are_usable(self) -> None:
    assert resolve(invoice_={"payment_link_url": LINK}).kind == "bank_app"
    assert resolve(invoice_={"payment_link_url": LINK}, company_={"bankgiro": None, "swish": None}).kind == "payment_link"

  def test_uses_the_english_caption_on_an_english_invoice(self) -> None:
    assert resolve(lang="en").caption == INVOICE_QR_CAPTIONS["en"]["bank_app"]
    assert resolve(lang="en", customer=PRIVATE).caption == "Scan to pay with Swish"

  def test_follows_the_company_default_when_the_invoice_has_no_override(self) -> None:
    matches(resolve(company_={"invoice_qr_mode": "swish"}), kind="swish", mode="swish")
    assert resolve(company_={"invoice_qr_mode": "none"}, invoice_={"qr_mode": "bank_app"}).kind == "bank_app"


DANISH_BUSINESS = {"customer_type": "eu_business", "country": "DK"}


class TestResolveInvoicePaymentQrAutoAndACustomerOutsideSweden:
  def test_prints_none_foreign_customer_for_a_danish_business(self) -> None:
    assert resolve(customer=DANISH_BUSINESS) == none("auto", "foreign_customer")
    assert resolve(customer={"customer_type": "individual", "country": "DK"}) == none("auto", "foreign_customer")

  def test_prints_the_payment_link_for_a_danish_business_when_the_invoice_has_one(self) -> None:
    matches(resolve(customer=DANISH_BUSINESS, invoice_={"payment_link_url": LINK}), kind="payment_link", mode="auto", payload=LINK)

  def test_leaves_an_explicit_mode_alone_the_user_chose_it(self) -> None:
    matches(resolve(customer=DANISH_BUSINESS, invoice_=with_mode("bank_app")), kind="bank_app", mode="bank_app")
    matches(resolve(customer=DANISH_BUSINESS, invoice_=with_mode("swish")), kind="swish", mode="swish")

  def test_still_gives_a_swedish_private_customer_swish(self) -> None:
    matches(resolve(customer={"customer_type": "individual", "country": "SE"}), kind="swish", mode="auto")

  def test_treats_a_missing_or_empty_country_as_sweden(self) -> None:
    assert resolve(customer={"customer_type": "swedish_business", "country": None}).kind == "bank_app"
    assert resolve(customer={"customer_type": "individual", "country": None}).kind == "swish"
    assert resolve(customer={"customer_type": "swedish_business", "country": ""}).kind == "bank_app"

  def test_reads_a_lower_case_code_or_a_legacy_country_name_the_way_the_rest_of_the_codebase_does(self) -> None:
    assert resolve(customer={"customer_type": "swedish_business", "country": "Sverige"}).kind == "bank_app"
    assert resolve(customer={"customer_type": "swedish_business", "country": "Sweden"}).kind == "bank_app"
    assert resolve(customer={"customer_type": "eu_business", "country": "dk"}).reason == "foreign_customer"


class TestResolveInvoicePaymentQrAnExplicitModeNeverFallsBack:
  def test_none_prints_none(self) -> None:
    assert resolve(invoice_=with_mode("none")) == none("none", "mode_none")

  def test_swish_without_a_swish_number_prints_none_not_the_bank_app_code(self) -> None:
    assert resolve(invoice_=with_mode("swish"), company_={"swish": None}) == none("swish", "no_swish")

  def test_swish_explains_a_hidden_an_invalid_or_a_foreign_currency_swish(self) -> None:
    assert resolve(invoice_=with_mode("swish"), company_={"invoice_show_swish": False}).reason == "swish_hidden"
    assert resolve(invoice_=with_mode("swish"), company_={"swish": "0812345"}).reason == "invalid_swish"
    assert resolve(invoice_=with_mode("swish", currency="EUR")).reason == "currency_not_sek"

  def test_bank_app_explains_each_missing_piece(self) -> None:
    def bank_app(company_overrides: dict[str, Any], **invoice_overrides: Any) -> ResolvedInvoicePaymentQr:
      return resolve(invoice_=with_mode("bank_app", **invoice_overrides), company_=company_overrides)

    matches(bank_app({"bankgiro": None}), kind=None, reason="no_printed_giro")
    assert bank_app({"invoice_show_bankgiro": False}).reason == "no_printed_giro"
    assert bank_app({"bankgiro": "5050-1056"}).reason == "invalid_giro"
    # A printed giro with a wrong check digit is not routed around to the bank account.
    assert bank_app({"bankgiro": "5050-1056", "clearing_number": "6000", "account_number": "658159712"}).reason == "invalid_giro"
    matches(bank_app({"bankgiro": None, "clearing_number": "6000", "account_number": "658159712"}), kind=None, reason="bank_account_only")
    assert bank_app({"org_number": None}).reason == "no_org_number"
    assert bank_app({}, invoice_number=None, status="draft").reason == "no_invoice_number"
    assert bank_app({}, currency="USD").reason == "currency_not_sek"
    assert bank_app({"company_name": ""}).reason == "incomplete_details"

  def test_bank_app_pays_to_a_printed_plusgiro_when_the_bankgiro_is_hidden(self) -> None:
    qr = resolve(invoice_=with_mode("bank_app"), company_={"invoice_show_bankgiro": False, "plusgiro": "123456-6"})
    assert qr.kind == "bank_app"
    assert json.loads(qr.payload or "")["pt"] == "PG"

  def test_bank_app_pays_to_the_giro_beside_a_bank_account_and_prints_none_for_the_account_alone(self) -> None:
    def qr(**overrides: Any) -> ResolvedInvoicePaymentQr:
      return resolve(invoice_=with_mode("bank_app"), company_={"clearing_number": "8169-5", "account_number": "9139876057", **overrides})

    payload = json.loads(qr().payload or "")
    assert (payload["pt"], payload["acc"]) == ("BG", "5050-1055")
    assert qr(bankgiro=None) == none("bank_app", "bank_account_only")
    assert qr(invoice_show_bankgiro=False) == none("bank_app", "bank_account_only")

  def test_payment_link_prints_the_link_or_none_without_one(self) -> None:
    matches(resolve(invoice_=with_mode("payment_link", payment_link_url=LINK)), kind="payment_link", payload=LINK, caption="Skanna för att betala online")
    assert resolve(invoice_=with_mode("payment_link")) == none("payment_link", "no_payment_link")


class TestResolveInvoicePaymentQrWhatTheCodeAsksFor:
  def test_encodes_att_betala_after_a_rot_rut_deduction_not_the_invoice_total(self) -> None:
    qr = resolve(customer=PRIVATE, invoice_={"total": 1250, "deduction_total": 625})
    matches(qr, kind="swish", amount=625, payload="C1234567890;625.00;10234;0")

  def test_applies_oresavrundning_before_the_deduction_like_the_totals_block(self) -> None:
    qr = resolve(customer=PRIVATE, invoice_={"total": Decimal("1250.49"), "ore_rounding": True, "deduction_total": 625})
    matches(qr, amount=625, payload="C1234567890;625.00;10234;0")

  def test_encodes_the_remainder_of_a_partly_paid_invoice_for_swish_and_the_bank_app_alike(self) -> None:
    partly = {"status": "partially_paid", "paid_amount": 5000, "remaining_amount": 7500}
    matches(resolve(customer=PRIVATE, invoice_=partly), kind="swish", amount=7500, payload="C1234567890;7500.00;10234;0")
    bank = resolve(invoice_=partly)
    matches(bank, kind="bank_app", amount=7500)
    assert json.loads(bank.payload or "")["due"] == 7500

  def test_never_prints_a_link_on_a_partly_paid_invoice_its_amount_was_fixed_at_creation(self) -> None:
    partly = {"status": "partially_paid", "paid_amount": 5000, "remaining_amount": 7500, "payment_link_url": LINK}
    matches(resolve(invoice_=with_mode("payment_link", **partly)), kind=None, reason="partly_paid")

  def test_prints_none_when_a_deduction_leaves_nothing_to_pay(self) -> None:
    assert resolve(invoice_={"total": 1250, "deduction_total": 1250}) == none("auto", "nothing_due")


class TestResolveInvoicePaymentQrDocumentsThatAskForNoPayment:
  def test_never_prints_a_code_on_a_paid_cancelled_or_credited_invoice_whatever_the_mode(self) -> None:
    for status in ("paid", "cancelled", "credited"):
      for mode in ("auto", "bank_app", "swish", "payment_link"):
        qr = resolve(customer=PRIVATE, invoice_=with_mode(mode, status=status, paid_amount=12500 if status == "paid" else None, payment_link_url=LINK))
        assert qr == none(mode, "not_payable"), f"{status} / {mode}"

  def test_never_prints_a_code_on_a_credit_note_proforma_quote_or_delivery_note(self) -> None:
    matches(resolve(invoice_={"credited_invoice_id": "inv-orig", "total": -12500}), kind=None, reason="not_payable")
    for document_type in ("proforma", "quote", "delivery_note"):
      matches(resolve(invoice_={"document_type": document_type}), kind=None, reason="not_payable")

  @pytest.mark.parametrize(
    ("status", "payable"),
    [("draft", True), ("sent", True), ("overdue", True), ("partially_paid", True), ("paid", False), ("cancelled", False), ("credited", False)],
  )
  def test_status_the_bank_app_and_swish_codes_agree_that_it_asks_for_a_payment(self, status: str, payable: bool) -> None:
    status_invoice = {
      "status": status,
      "paid_amount": 12500 if status == "paid" else 5000 if status == "partially_paid" else None,
      "remaining_amount": 0 if status == "paid" else 7500 if status == "partially_paid" else 12500,
    }
    assert (resolve(invoice_=with_mode("bank_app", **status_invoice)).kind is not None) is payable, "bank app"
    assert (resolve(invoice_=with_mode("swish", **status_invoice)).kind is not None) is payable, "Swish"


class TestDescribeInvoicePaymentQr:
  def test_names_the_kind_or_none_with_the_reason(self) -> None:
    assert describe_invoice_payment_qr(resolve()) == "bank_app"
    assert describe_invoice_payment_qr(resolve(invoice_=with_mode("none"))) == "none:mode_none"


class TestAutogiroInvoicesPrintNoCode:
  AUTOGIRO = {"autogiro_payer_number": "556677"}

  @pytest.mark.parametrize("mode", ["auto", "bank_app", "swish", "payment_link"])
  def test_none_with_the_autogiro_reason_whatever_the_mode(self, mode: str) -> None:
    assert resolve(invoice_=with_mode(mode, **self.AUTOGIRO, payment_link_url=LINK)) == none(mode, "autogiro")

  def test_a_private_customer_gets_no_swish_code_either(self) -> None:
    matches(resolve(invoice_=self.AUTOGIRO, customer=PRIVATE), kind=None, reason="autogiro")

  def test_keeps_the_more_basic_reasons_first_mode_none_then_not_a_payment_request(self) -> None:
    assert resolve(invoice_=with_mode("none", **self.AUTOGIRO)).reason == "mode_none"
    assert resolve(invoice_={**self.AUTOGIRO, "status": "paid", "paid_amount": 12500, "remaining_amount": 0}).reason == "not_payable"

  def test_says_so_in_the_log_form(self) -> None:
    assert describe_invoice_payment_qr(resolve(invoice_=self.AUTOGIRO)) == "none:autogiro"

  def test_an_empty_payer_number_is_no_autogiro_invoice(self) -> None:
    assert resolve(invoice_={"autogiro_payer_number": ""}).kind == "bank_app"
