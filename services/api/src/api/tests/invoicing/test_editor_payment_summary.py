"""Port of src/lib/invoices/editor/__tests__/payment-summary.test.ts (18): the invoice editor's Betalning summary
(api.invoices.editor_payment_summary) over the PDF's own payment rows and QR resolver. purchasing's luhn helpers are
stubs; the invoicing conftest fakes them with their TS behavior."""

from typing import Any

from api.invoices.editor_payment_summary import build_editor_payment_summary, describe_editor_payment_summary, payment_reason, payment_terms_texts
from api.tests.fixtures.accounted_rows import make_company_settings


def settings(**overrides: Any) -> dict[str, Any]:
  """Invented company: a bankgiro with a valid check digit, an org number, Swish stored but hidden."""
  return make_company_settings(
    **{
      "company_name": "Exempelbolaget AB",
      "org_number": "5566778899",
      "bank_name": "Exempelbanken",
      "bankgiro": "5050-1055",
      "swish": "1234567890",
      "invoice_show_swish": False,
      "invoice_qr_mode": "auto",
      **overrides,
    }
  )


def input_(invoice: dict[str, Any] | None = None, **rest: Any) -> dict[str, Any]:
  return {
    "settings": settings(),
    "currency": "SEK",
    "payee": None,
    "customer": {"customer_type": "swedish_business"},
    "lang": "sv",
    "autoPaymentLink": False,
    **rest,
    "invoice": {
      "invoice_number": "1043",
      "document_type": "invoice",
      "total": 12500,
      "deduction_total": 0,
      "ore_rounding": True,
      "qr_mode": None,
      "payment_link_url": None,
      "due_date": "2026-11-01",
      "invoice_date": "2026-10-02",
      **(invoice or {}),
    },
  }


SV_OCR = {"lang": "sv", "showOcr": True}

EUR_ACCOUNT = {
  "bank_name": "Exempelbanken",
  "clearing_number": None,
  "account_number": None,
  "bankgiro": None,
  "plusgiro": None,
  "swish": None,
  "iban": "SE4550000000058398257466",
  "bic": "ESSESESS",
  "bank_code": None,
  "foreign_account_number": None,
}


class TestBuildEditorPaymentSummary:
  def test_summarizes_a_bankgiro_with_ocr_and_the_bank_app_code(self) -> None:
    summary = build_editor_payment_summary(input_())
    assert summary.bank_name == "Exempelbanken"
    assert [row.key for row in summary.methods] == ["bankgiro"]
    assert summary.reference == "ocr"
    assert summary.qr.kind == "bank_app"
    assert summary.payee_missing is False
    assert describe_editor_payment_summary(summary) == [
      {"kind": "text", "text": "Exempelbanken"},
      {"kind": "key", "key": "method_bankgiro_ocr", "values": {"number": "5050-1055"}},
      {"kind": "key", "key": "qr_bank_app"},
    ]

  def test_names_the_other_ways_to_pay_after_the_first_and_swish_first_for_a_private_person(self) -> None:
    summary = build_editor_payment_summary(input_(settings=settings(invoice_show_swish=True), customer={"customer_type": "individual"}))
    assert summary.qr.kind == "swish"
    assert describe_editor_payment_summary(summary) == [
      {"kind": "text", "text": "Exempelbanken"},
      {"kind": "key", "key": "method_bankgiro_ocr", "values": {"number": "5050-1055"}},
      {"kind": "others", "methods": ["swish"]},
      {"kind": "key", "key": "qr_swish"},
    ]

  def test_says_meddelande_and_no_code_when_only_a_bank_account_prints(self) -> None:
    summary = build_editor_payment_summary(input_(settings=settings(bankgiro=None, clearing_number="6000", account_number="658159712")))
    assert summary.reference == "message"
    assert (summary.qr.kind, summary.qr.reason) == (None, "bank_account_only")
    assert describe_editor_payment_summary(summary) == [
      {"kind": "text", "text": "Exempelbanken"},
      {"kind": "key", "key": "method_bank_account", "values": {"number": "6000-658159712"}},
      {"kind": "key", "key": "reference_message"},
    ]

  def test_prints_the_payee_the_invoice_chose_instead_of_the_company_default(self) -> None:
    payee = {
      "bank_name": "Andra banken",
      "clearing_number": None,
      "account_number": None,
      "bankgiro": None,
      "plusgiro": "4711-3",
      "swish": None,
      "iban": None,
      "bic": None,
      "bank_code": None,
      "foreign_account_number": None,
    }
    summary = build_editor_payment_summary(input_(payee=payee))
    assert summary.bank_name == "Andra banken"
    assert [row.key for row in summary.methods] == ["plusgiro"]

  def test_flags_a_missing_payee_and_tells_hidden_details_from_absent_ones(self) -> None:
    none = build_editor_payment_summary(input_(settings=settings(bankgiro=None, swish=None, bank_name=None)))
    assert none.payee_missing is True
    assert none.stored_account_usable is False
    assert describe_editor_payment_summary(none) == []
    assert payment_reason(none, SV_OCR) is None

    hidden = build_editor_payment_summary(input_(settings=settings(invoice_show_bankgiro=False)))
    assert hidden.payee_missing is True
    assert hidden.stored_account_usable is True
    assert payment_reason(hidden, SV_OCR) == {"key": "reason_details_hidden", "action": "open_panel"}

  def test_counts_a_payment_link_as_a_part_but_never_as_the_payee(self) -> None:
    summary = build_editor_payment_summary(input_({"payment_link_url": "https://pay.example.com/abc"}))
    assert summary.payment_link == "printed"
    assert {"kind": "key", "key": "link_printed"} in describe_editor_payment_summary(summary)
    link_only = build_editor_payment_summary(input_({"payment_link_url": "https://pay.example.com/abc"}, settings=settings(bankgiro=None, swish=None)))
    assert link_only.payee_missing is True

  def test_takes_a_printed_payment_link_as_payable_when_the_stored_account_is_hidden_as_the_preview_does(self) -> None:
    # The send check passes (a bankgiro is stored) and the link is a way to pay that prints: the editor must not open
    # the payee fix on every send either.
    summary = build_editor_payment_summary(input_({"payment_link_url": "https://pay.example.com/abc"}, settings=settings(invoice_show_bankgiro=False)))
    assert summary.methods == []
    assert summary.payee_missing is False
    assert summary.qr.kind == "payment_link"
    assert describe_editor_payment_summary(summary) == [{"kind": "key", "key": "link_printed"}, {"kind": "key", "key": "qr_payment_link"}]
    assert payment_reason(summary, SV_OCR) is None

  def test_does_not_take_a_bic_alone_as_a_way_to_pay(self) -> None:
    summary = build_editor_payment_summary(input_(settings=settings(bankgiro=None, bic="ESSESESS")))
    assert summary.stored_account_usable is True
    assert summary.payee_missing is True

  def test_uses_the_invoice_qr_mode_over_the_company_setting(self) -> None:
    summary = build_editor_payment_summary(input_({"qr_mode": "none"}))
    assert (summary.qr.kind, summary.qr.reason) == (None, "mode_none")
    assert payment_reason(summary, SV_OCR) is None


def reason(ctx: dict[str, Any] | None = None, invoice: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any] | None:
  return payment_reason(build_editor_payment_summary(input_(invoice, **overrides)), ctx or SV_OCR)


class TestPaymentReason:
  def test_is_silent_when_a_code_prints(self) -> None:
    assert reason() is None

  def test_explains_a_missing_giro_and_bank_account_with_ocr_only_on_a_swedish_invoice_that_shows_it(self) -> None:
    # Only an IBAN prints: something to pay to, but nothing the bank-app code takes.
    no_account = {"settings": settings(bankgiro=None, iban="SE4550000000058398257466", bic="ESSESESS")}
    assert reason(**no_account) == {"key": "reason_no_giro_ocr", "action": "add_account"}
    assert reason({"lang": "en", "showOcr": True}, **no_account) == {"key": "reason_no_giro", "action": "add_account"}
    assert reason({"lang": "sv", "showOcr": False}, **no_account) == {"key": "reason_no_giro", "action": "add_account"}

  def test_explains_that_a_bank_account_alone_gives_no_code_and_that_the_account_still_prints(self) -> None:
    bank_only = {"settings": settings(bankgiro=None, clearing_number="6000", account_number="658159712")}
    assert reason(**bank_only) == {"key": "reason_bank_account_only_ocr", "action": "add_account"}
    assert reason({"lang": "en", "showOcr": True}, **bank_only) == {"key": "reason_bank_account_only", "action": "add_account"}
    assert reason({"lang": "sv", "showOcr": False}, **bank_only) == {"key": "reason_bank_account_only", "action": "add_account"}

  def test_explains_a_wrong_giro_check_digit(self) -> None:
    assert reason(settings=settings(bankgiro="5050-1056")) == {"key": "reason_invalid_giro", "action": "fix_account"}

  def test_writes_an_iban_in_groups_of_four(self) -> None:
    summary = build_editor_payment_summary(input_(currency="EUR", settings=settings(invoice_payment_accounts={"EUR": EUR_ACCOUNT})))
    assert describe_editor_payment_summary(summary)[1] == {"kind": "key", "key": "method_iban", "values": {"number": "SE45 5000 0000 0583 9825 7466"}}

  def test_explains_a_foreign_currency(self) -> None:
    assert reason(currency="EUR", settings=settings(invoice_payment_accounts={"EUR": EUR_ACCOUNT})) == {"key": "reason_currency", "action": None}

  def test_explains_an_explicit_swish_choice_that_cannot_print(self) -> None:
    assert reason(invoice={"qr_mode": "swish"}) == {"key": "reason_swish_hidden", "action": "open_panel"}
    assert reason(invoice={"qr_mode": "swish"}, settings=settings(swish=None)) == {"key": "reason_no_swish", "action": "open_panel"}

  def test_explains_why_a_customer_abroad_gets_no_bank_app_or_swish_code(self) -> None:
    assert reason(customer={"customer_type": "eu_business", "country": "DK"}) == {"key": "reason_foreign_customer", "action": None}
    assert reason(customer={"customer_type": "swedish_business", "country": "SE"}) is None

  def test_promises_the_link_code_at_send_when_stripe_creates_the_link(self) -> None:
    assert reason(autoPaymentLink=True, settings=settings(bankgiro=None, clearing_number="6000", account_number="658159712")) == {
      "key": "reason_link_at_send",
      "action": None,
    }
    assert reason(invoice={"qr_mode": "payment_link"}) == {"key": "reason_no_link", "action": "open_panel"}

  def test_names_a_missing_org_number(self) -> None:
    assert reason(settings=settings(org_number=None)) == {"key": "reason_no_org_number", "action": None}


class TestPaymentTermsTexts:
  def test_lists_the_set_texts_first_line_each(self) -> None:
    assert payment_terms_texts({"invoice_credit_terms_text": "Betalning inom 30 dagar.\nAndra raden.", "invoice_late_fee_text": "  "}) == [
      "Betalning inom 30 dagar."
    ]
    assert payment_terms_texts(None) == []

  def test_names_the_texts_an_english_invoice_prints_the_english_ones_where_set(self) -> None:
    texts = {
      "invoice_credit_terms_text": "Betalning inom 30 dagar.",
      "invoice_late_fee_text": "Dröjsmålsränta enligt räntelagen.",
      "invoice_credit_terms_text_en": "Payment within 30 days.",
      "invoice_late_fee_text_en": None,
    }
    assert payment_terms_texts(texts, "en") == ["Payment within 30 days.", "Dröjsmålsränta enligt räntelagen."]
    assert payment_terms_texts(texts, "sv") == ["Betalning inom 30 dagar.", "Dröjsmålsränta enligt räntelagen."]

  def test_leaves_the_late_payment_terms_out_on_a_rantefaktura_as_its_pdf_does(self) -> None:
    texts = {
      "invoice_credit_terms_text": "Betalning inom 30 dagar.",
      "invoice_late_fee_text": "Dröjsmålsränta enligt räntelagen.",
      "invoice_late_fee_text_en": "Interest on late payment.",
    }
    assert payment_terms_texts(texts, "sv", late_interest_invoice=True) == ["Betalning inom 30 dagar."]
    assert payment_terms_texts(texts, "en", late_interest_invoice=True) == ["Betalning inom 30 dagar."]
