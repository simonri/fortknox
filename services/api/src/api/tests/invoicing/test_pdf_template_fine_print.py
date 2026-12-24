"""Port of src/lib/invoices/__tests__/pdf-template-fine-print.test.ts (7 cases) and fine-print.test.ts (3 cases).

The fine print (Dröjsmålsränta, Betalningsvillkor) follows the invoice's language (crm#1735): an English invoice prints
the English text of each where the company has set one and the Swedish text where it has not, so it never prints less
than before. A Swedish invoice prints the Swedish texts."""

from typing import Any

import pytest
from api.invoices.fine_print import InvoiceFinePrint, invoice_fine_print
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, text_leaves

LATE_FEE_SV = "Vid betalning efter förfallodagen debiteras dröjsmålsränta enligt räntelagen."
TERMS_SV = "Anmärkningar på fakturan ska göras inom 8 dagar."
LATE_FEE_EN = "Interest is charged on payments made after the due date."
TERMS_EN = "Any remarks on this invoice must be made within 8 days."

ITEMS: list[dict[str, Any]] = [
  {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimmar",
    "quantity": 1,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 1000,
    "vat_rate": 25,
    "vat_amount": 250,
    "created_at": "2026-11-01T00:00:00Z",
  }
]


def invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "id": "inv-1",
      "status": "sent",
      "invoice_number": "1042",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "remaining_amount": 1250,
      "reverse_charge_text": None,
      **overrides,
    }
  )


def leaves(language: str, settings: dict[str, Any], *, override: str | None = None, **overrides: Any) -> list[str]:
  company = make_company_settings(**{"invoice_late_fee_text": LATE_FEE_SV, "invoice_credit_terms_text": TERMS_SV, **settings})
  return text_leaves(pdf_props(invoice(**overrides), make_customer(language=language), ITEMS, company, language=override))


class TestInvoiceFinePrintLanguage:
  def test_prints_the_english_texts_on_an_english_invoice_when_the_company_has_set_them(self) -> None:
    text = leaves("en", {"invoice_late_fee_text_en": LATE_FEE_EN, "invoice_credit_terms_text_en": TERMS_EN})
    assert LATE_FEE_EN in text
    assert TERMS_EN in text
    assert LATE_FEE_SV not in text
    assert TERMS_SV not in text

  @pytest.mark.parametrize(
    "english",
    [
      # Unset (a row read before the English columns exist), null and blank alike.
      {},
      {"invoice_late_fee_text_en": None, "invoice_credit_terms_text_en": None},
      {"invoice_late_fee_text_en": "  ", "invoice_credit_terms_text_en": "\n"},
    ],
  )
  def test_prints_the_swedish_texts_on_an_english_invoice_when_no_english_text_is_set_never_nothing(self, english: dict[str, Any]) -> None:
    text = leaves("en", english)
    assert LATE_FEE_SV in text
    assert TERMS_SV in text

  def test_falls_back_text_by_text_an_english_late_fee_text_beside_the_swedish_payment_terms(self) -> None:
    text = leaves("en", {"invoice_late_fee_text_en": LATE_FEE_EN})
    assert LATE_FEE_EN in text
    assert TERMS_SV in text
    assert LATE_FEE_SV not in text

  def test_keeps_the_swedish_texts_on_a_swedish_invoice_whatever_english_texts_are_set(self) -> None:
    text = leaves("sv", {"invoice_late_fee_text_en": LATE_FEE_EN, "invoice_credit_terms_text_en": TERMS_EN})
    assert LATE_FEE_SV in text
    assert TERMS_SV in text
    assert LATE_FEE_EN not in text
    assert TERMS_EN not in text

  def test_follows_the_language_the_render_is_given_over_the_customer_card_as_the_rest_of_the_pdf_does(self) -> None:
    text = leaves("sv", {"invoice_late_fee_text_en": LATE_FEE_EN}, override="en")
    assert LATE_FEE_EN in text
    assert LATE_FEE_SV not in text

  def test_prints_no_fine_print_on_an_english_kreditfaktura_as_on_a_swedish_one(self) -> None:
    credit = invoice(credited_invoice_id="inv-0", total=-1250, subtotal=-1000, vat_amount=-250)
    company = make_company_settings(invoice_late_fee_text=LATE_FEE_SV, invoice_late_fee_text_en=LATE_FEE_EN)
    text = text_leaves(pdf_props(credit, make_customer(language="en"), ITEMS, company, original_invoice_number="1041"))
    assert LATE_FEE_EN not in text
    assert LATE_FEE_SV not in text


class TestARantefakturaPrintsNoLatePaymentTermsOfItsOwn:
  @pytest.mark.parametrize("language", ["sv", "en"])
  def test_leaves_out_drojsmalsranta_and_keeps_the_payment_terms_in_both_languages(self, language: str) -> None:
    text = leaves(language, {"invoice_late_fee_text_en": LATE_FEE_EN}, is_late_interest_invoice=True)
    assert LATE_FEE_SV not in text
    assert LATE_FEE_EN not in text
    assert TERMS_SV in text


SWEDISH = {"invoice_late_fee_text": "Dröjsmålsränta enligt räntelagen.", "invoice_credit_terms_text": "Betalning inom 30 dagar."}
ENGLISH = {"invoice_late_fee_text_en": "Interest.", "invoice_credit_terms_text_en": "Pay in 30 days."}


class TestInvoiceFinePrint:
  def test_gives_a_swedish_invoice_the_swedish_texts_as_stored(self) -> None:
    assert invoice_fine_print({**SWEDISH, **ENGLISH}, "sv") == InvoiceFinePrint("Dröjsmålsränta enligt räntelagen.", "Betalning inom 30 dagar.")

  def test_gives_an_english_invoice_the_english_texts_where_set_the_swedish_ones_where_not(self) -> None:
    assert invoice_fine_print({**SWEDISH, **ENGLISH}, "en") == InvoiceFinePrint("Interest.", "Pay in 30 days.")
    assert invoice_fine_print({**SWEDISH, "invoice_credit_terms_text_en": "   "}, "en") == InvoiceFinePrint(
      "Dröjsmålsränta enligt räntelagen.", "Betalning inom 30 dagar."
    )

  def test_treats_blank_null_and_non_string_values_as_unset(self) -> None:
    settings = {"invoice_late_fee_text": " ", "invoice_credit_terms_text": None, "invoice_late_fee_text_en": 7}
    assert invoice_fine_print(settings, "en") == InvoiceFinePrint(None, None)
    assert invoice_fine_print(None, "en") == InvoiceFinePrint(None, None)
