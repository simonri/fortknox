"""The invoice PDF template's printed text (api.invoices.pdf_template), ports of these Accounted tests in
src/lib/invoices/__tests__/:

- pdf-template-amounts.test.ts: formatPdfCurrency's minus and the VAT breakdown;
- pdf-template-branding.test.ts: brandingFromCompanySettings;
- pdf-template-logo-slot-name.test.ts: the logo slot prints the company name without a logo;
- pdf-template-ocr.test.ts: the OCR row needs a giro the page prints;
- pdf-template-notices.test.ts: statutory notices follow the document language;
- pdf-template-deduction.test.ts: the ROT/RUT box's personnummer and fakturamodellen wording;
- pdf-template-quote.test.ts: the offert PDF.

Where the TS read InvoicePDF()'s element tree (treeText), these read the rendered HTML's text leaves in document order
(tests/invoicing/pdf_doc.py); where it read the PDF bytes, the PDF.
"""

import re
from typing import Any

from api.invoices.pdf_parts import InvoiceBranding, branding_from_company_settings, format_pdf_currency, localize_vat_notice
from api.invoices.pdf_template import build_pdf_vat_breakdown
from api.invoices.vat_rules import (
  DOMESTIC_REVERSE_CHARGE_NOTICE,
  EU_REVERSE_CHARGE_NOTICE,
  EXPORT_GOODS_NOTICE_SV,
  EXPORT_SERVICES_NOTICE_SV,
  LEGACY_EXPORT_NOTICE_SV,
  OUTSIDE_SCOPE_NOTICE_SV,
  get_vat_rules,
  resolve_invoice_vat_rules,
)
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_page_texts, pdf_props, render, tree_text
from api.tests.parties.owner_fakes import encrypt_personnummer

# ── pdf-template-amounts.test.ts ─────────────────────────────────────────────────────────────────────────────────


def amount_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Invoice row",
    "quantity": 1,
    "unit": "st",
    "unit_price": 100,
    "line_total": 100,
    "vat_rate": 25,
    "vat_amount": 25,
    **overrides,
  }


class TestFormatPdfCurrency:
  def test_uses_a_pdf_safe_minus_for_swedish_negative_amounts(self) -> None:
    formatted = format_pdf_currency(-12.34, "SEK", "sv")
    assert formatted == "-12,34 SEK"
    assert "−" not in formatted

  def test_preserves_english_negative_amount_formatting(self) -> None:
    assert format_pdf_currency(-12.34, "SEK", "en") == "-12.34 SEK"

  def test_does_not_change_positive_swedish_amount_formatting(self) -> None:
    assert format_pdf_currency(18_992.2, "SEK", "sv") == "18 992,20 SEK"


class TestBuildPdfVatBreakdown:
  def test_subtracts_a_negative_adjustment_from_its_vat_group(self) -> None:
    breakdown = build_pdf_vat_breakdown(
      [amount_item(id="sale", line_total=100, vat_amount=25), amount_item(id="deduction", line_total=-12.34, vat_amount=-3.09)]
    )
    assert breakdown[25] == {"base": 87.66, "vat": 21.91}

  def test_keeps_whole_credit_note_vat_groups_negative(self) -> None:
    assert build_pdf_vat_breakdown([amount_item(line_total=-100, vat_amount=-25)])[25] == {"base": -100, "vat": -25}

  def test_keeps_mixed_vat_rates_signed_and_excludes_text_rows(self) -> None:
    breakdown = build_pdf_vat_breakdown(
      [
        amount_item(id="rate-25", line_total=200, vat_rate=25, vat_amount=50),
        amount_item(id="rate-12", line_total=100, vat_rate=12, vat_amount=12),
        amount_item(id="rate-12-deduction", line_total=-20, vat_rate=12, vat_amount=-2.4),
        amount_item(id="text", line_type="text", line_total=999, vat_rate=25, vat_amount=999),
      ]
    )
    assert breakdown[25] == {"base": 200, "vat": 50}
    assert breakdown[12] == {"base": 80, "vat": 9.6}


# ── pdf-template-branding.test.ts ────────────────────────────────────────────────────────────────────────────────


class TestBrandingFromCompanySettings:
  def test_returns_the_saved_branding_values_when_the_company_has_them_set(self) -> None:
    company = make_company_settings(
      invoice_primary_color="#c2410c",
      invoice_accent_color="#84a98c",
      invoice_font_family="Times-Roman",
      invoice_header_text="Thank you for your business",
      invoice_footer_text="Visit us at example.com",
    )
    assert branding_from_company_settings(company) == InvoiceBranding(
      primary_color="#c2410c",
      accent_color="#84a98c",
      font_family="Times-Roman",
      header_text="Thank you for your business",
      footer_text="Visit us at example.com",
    )

  def test_returns_the_legacy_defaults_when_the_company_has_un_set_branding(self) -> None:
    assert branding_from_company_settings(make_company_settings()) == InvoiceBranding(
      primary_color="#1a1a1a", accent_color="#666666", font_family="Helvetica", header_text=None, footer_text=None
    )

  def test_survives_a_legacy_db_row_that_returns_null_for_the_branding_columns(self) -> None:
    legacy_row = {
      "company_id": "company-1",
      "invoice_primary_color": None,
      "invoice_accent_color": None,
      "invoice_font_family": None,
      "invoice_header_text": None,
      "invoice_footer_text": None,
    }
    # The TS's undefined (colors, font) and null (texts) are both None here.
    assert branding_from_company_settings(legacy_row) == InvoiceBranding()


# ── pdf-template-logo-slot-name.test.ts ──────────────────────────────────────────────────────────────────────────


class TestLogoSlotWithoutALogo:
  def test_prints_the_company_name_even_when_the_old_switch_is_stored_as_off(self) -> None:
    def name_count(show_company_name: bool) -> int:
      company = make_company_settings(company_name="Slotnamn Konsult AB", logo_url=None, invoice_show_company_name=show_company_name)
      pdf = render(pdf_props(make_invoice(invoice_number="1043"), make_customer(), [], company))
      return "\n".join(pdf_page_texts(pdf)).count("Slotnamn Konsult AB")

    assert name_count(False) == name_count(True)
    assert name_count(False) > 0


# ── pdf-template-ocr.test.ts ─────────────────────────────────────────────────────────────────────────────────────

OCR_ITEMS = [
  {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimmar",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "created_at": "2026-01-15T00:00:00Z",
  }
]


def ocr_page_text(company: dict[str, Any], language: str = "sv") -> str:
  invoice = make_invoice(status="sent", invoice_number="10234")
  return tree_text(pdf_props(invoice, make_customer(language=language), OCR_ITEMS, company))


class TestOcrRowOnlyWithAPrintedGiro:
  def test_prints_the_bankgiro_and_the_ocr_reference(self) -> None:
    text = ocr_page_text(make_company_settings(bankgiro="5050-1055"))
    assert "Bankgiro" in text
    assert "OCR/Referens" in text
    assert "102343" in text

  def test_prints_no_ocr_row_when_the_only_giro_is_hidden(self) -> None:
    text = ocr_page_text(make_company_settings(bankgiro="5050-1055", invoice_show_bankgiro=False))
    assert "Bankgiro" not in text
    assert "OCR/Referens" not in text
    assert "102343" not in text

  def test_keeps_the_ocr_row_when_the_bankgiro_is_hidden_but_the_plusgiro_prints(self) -> None:
    text = ocr_page_text(make_company_settings(bankgiro="5050-1055", invoice_show_bankgiro=False, plusgiro="4567-4"))
    assert "Bankgiro" not in text
    assert "Plusgiro" in text
    assert "OCR/Referens" in text


# ── pdf-template-notices.test.ts ─────────────────────────────────────────────────────────────────────────────────

NOTICE_ITEMS = [
  {
    "id": "item-1",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Retainer",
    "quantity": 1,
    "unit": "st",
    "unit_price": 2500,
    "line_total": 2500,
    "vat_rate": 0,
    "vat_amount": 0,
    "created_at": "2026-09-05T00:00:00Z",
  }
]

NOTICE_COMPANY = make_company_settings(f_skatt=True, vat_registered=True)


def notice_text(invoice: dict[str, Any], language: str) -> str:
  customer = make_customer(language=language, country="GB", customer_type="non_eu_business")
  # The footer keeps each statutory part whole with no-break spaces.
  return tree_text(pdf_props(invoice, customer, NOTICE_ITEMS, NOTICE_COMPANY, payment_qr=None)).replace(" ", " ")


def export_invoice(**overrides: Any) -> dict[str, Any]:
  """A GBP proforma to a non-EU customer, stamped with the export notice as get_vat_rules() writes it."""
  return make_invoice(
    **{
      "id": "inv-1",
      "status": "sent",
      "document_type": "proforma",
      "currency": "GBP",
      "subtotal": 2500,
      "vat_rate": 0,
      "vat_amount": 0,
      "total": 2500,
      "vat_treatment": "export",
      "reverse_charge_text": get_vat_rules("non_eu_business").reverse_charge_text,
      **overrides,
    }
  )


class TestStatutoryNoticesFollowTheDocumentLanguage:
  def test_renders_the_stored_swedish_services_notice_in_english_on_an_english_pdf(self) -> None:
    text = notice_text(export_invoice(), "en")
    assert "Service supplied outside Sweden, not subject to Swedish VAT (ML 6 kap. 33 §, Swedish VAT Act)." in text
    assert EXPORT_SERVICES_NOTICE_SV not in text

  def test_keeps_the_swedish_services_notice_on_a_swedish_pdf(self) -> None:
    text = notice_text(export_invoice(), "sv")
    assert EXPORT_SERVICES_NOTICE_SV in text
    assert "Service supplied outside Sweden" not in text

  def test_renders_the_goods_export_notice_in_the_document_language(self) -> None:
    goods = export_invoice(moms_ruta="36", reverse_charge_text=EXPORT_GOODS_NOTICE_SV)
    assert "Export outside the EU, exempt from Swedish VAT (ML 10 kap. 64 §, Swedish VAT Act)." in notice_text(goods, "en")
    assert EXPORT_GOODS_NOTICE_SV in notice_text(goods, "sv")

  def test_prints_an_older_invoice_stamped_with_the_earlier_export_notice_as_it_was_issued(self) -> None:
    older = export_invoice(reverse_charge_text=LEGACY_EXPORT_NOTICE_SV)
    assert "Sale outside the EU, exempt from Swedish VAT (ML 10 kap., Swedish VAT Act)." in notice_text(older, "en")
    assert LEGACY_EXPORT_NOTICE_SV in notice_text(older, "sv")

  def test_prints_the_f_skatt_footer_as_approved_for_f_tax_with_the_swedish_term_kept(self) -> None:
    assert "Approved for F-tax (Godkänd för F-skatt)" in notice_text(export_invoice(), "en")
    sv = notice_text(export_invoice(), "sv")
    assert "Godkänd för F-skatt" in sv
    assert "Approved for F-tax" not in sv

  def test_prints_custom_or_unknown_reverse_charge_text_exactly_as_stored(self) -> None:
    custom = "Byggtjänst, omvänd betalningsskyldighet enligt ML 10 kap. 6 §"
    assert custom in notice_text(export_invoice(reverse_charge_text=custom), "en")
    assert localize_vat_notice(custom, "en") == custom

  def test_leaves_the_bilingual_eu_reverse_charge_notice_untouched_in_both_languages(self) -> None:
    assert localize_vat_notice(EU_REVERSE_CHARGE_NOTICE, "en") == EU_REVERSE_CHARGE_NOTICE
    assert localize_vat_notice(EU_REVERSE_CHARGE_NOTICE, "sv") == EU_REVERSE_CHARGE_NOTICE

  def test_stamps_the_shared_constants_at_create_time_so_the_pdf_match_cannot_drift(self) -> None:
    assert get_vat_rules("non_eu_business").reverse_charge_text == EXPORT_SERVICES_NOTICE_SV
    assert get_vat_rules("eu_business", True, "DE").reverse_charge_text == EU_REVERSE_CHARGE_NOTICE


def domestic_reverse_charge_text(language: str) -> str:
  """A SEK invoice to a Swedish construction business, stamped as resolve_invoice_vat_rules writes it."""
  invoice = make_invoice(
    id="inv-1",
    status="sent",
    document_type="invoice",
    currency="SEK",
    subtotal=2500,
    vat_rate=0,
    vat_amount=0,
    total=2500,
    vat_treatment="reverse_charge_domestic",
    moms_ruta="41",
    reverse_charge_text=DOMESTIC_REVERSE_CHARGE_NOTICE,
  )
  buyer = make_customer(language=language, country="SE", customer_type="swedish_business", vat_number="SE556677889901")
  return tree_text(pdf_props(invoice, buyer, NOTICE_ITEMS, NOTICE_COMPANY)).replace("\u00a0", " ")


class TestDomesticReverseChargeForConstructionServices:
  def test_prints_omvand_betalningsskyldighet_and_the_buyer_vat_number_on_a_swedish_pdf(self) -> None:
    text = domestic_reverse_charge_text("sv")
    assert DOMESTIC_REVERSE_CHARGE_NOTICE in text
    assert "SE556677889901" in text

  def test_prints_the_english_notation_skatteverket_accepts_on_an_english_pdf(self) -> None:
    text = domestic_reverse_charge_text("en")
    assert "Reverse charge, construction services" in text
    assert DOMESTIC_REVERSE_CHARGE_NOTICE not in text
    assert "SE556677889901" in text

  def test_stamps_the_shared_constant_at_create_time_so_the_pdf_match_cannot_drift(self) -> None:
    resolved = resolve_invoice_vat_rules(
      {"customer_type": "swedish_business", "vat_number": "SE556677889901", "country": "SE"},
      {"vat_treatment": "reverse_charge_domestic", "delivery_country": None},
    )
    assert resolved.ok and resolved.rules is not None and resolved.rules.reverse_charge_text == DOMESTIC_REVERSE_CHARGE_NOTICE
    assert localize_vat_notice(DOMESTIC_REVERSE_CHARGE_NOTICE, "sv") == DOMESTIC_REVERSE_CHARGE_NOTICE


def interest_text(language: str, **overrides: Any) -> str:
  """A räntefaktura: interest on a late payment, outside the scope of VAT."""
  invoice = make_invoice(
    **{
      "id": "inv-rf",
      "status": "sent",
      "currency": "SEK",
      "subtotal": 68.49,
      "vat_rate": 0,
      "vat_amount": 0,
      "total": 68.49,
      "vat_treatment": "outside_scope",
      "moms_ruta": None,
      "reverse_charge_text": OUTSIDE_SCOPE_NOTICE_SV,
      **overrides,
    }
  )
  items = [{**NOTICE_ITEMS[0], "description": "Dröjsmålsränta faktura 1042", "unit_price": 68.49, "line_total": 68.49, "revenue_account": "8313"}]
  buyer = make_customer(language=language, customer_type="swedish_business", country="SE")
  return tree_text(pdf_props(invoice, buyer, items, NOTICE_COMPANY)).replace("\u00a0", " ")


class TestOutsideTheScopeOfSwedishVat:
  def test_prints_the_notice_not_the_exemption_notice_and_no_vat_rate_not_even_0_percent(self) -> None:
    text = interest_text("sv")
    assert OUTSIDE_SCOPE_NOTICE_SV in text
    assert "Undantag från skatteplikt" not in text
    assert re.search(r"Moms 0\s?%", text) is None
    # The same lines as a momsfri sale do print the 0 % row.
    assert re.search(r"Moms 0\s?%", interest_text("sv", vat_treatment="exempt", reverse_charge_text=None)) is not None

  def test_prints_the_notice_in_english_on_an_english_pdf(self) -> None:
    text = interest_text("en")
    assert "Outside the scope of Swedish VAT" in text
    assert OUTSIDE_SCOPE_NOTICE_SV not in text
    assert localize_vat_notice(OUTSIDE_SCOPE_NOTICE_SV, "sv") == OUTSIDE_SCOPE_NOTICE_SV


# ── pdf-template-deduction.test.ts ───────────────────────────────────────────────────────────────────────────────


def deduction_text(invoice: dict[str, Any], language: str | None = None) -> str:
  items = [
    {
      "id": "item-1",
      "invoice_id": invoice["id"],
      "sort_order": 0,
      "line_type": "product",
      "description": "Städning",
      "quantity": 4,
      "unit": "tim",
      "unit_price": 500,
      "line_total": 2000,
      "vat_rate": 25,
      "vat_amount": 500,
      "deduction_type": "rut",
      "deduction_amount": 1250,
      "labor_hours": 4,
      "work_type": "STAD",
      "created_at": "2026-01-15T00:00:00Z",
    }
  ]
  return tree_text(pdf_props(invoice, make_customer(), items, make_company_settings(), language=language))


def rut_invoice(**overrides: Any) -> dict[str, Any]:
  return {**make_invoice(status="sent", invoice_number="2026-0001", total=2500), "deduction_total": 1250, **overrides}


class TestDeductionBoxPersonnummer:
  def test_derives_yyyymmdd_xxxx_from_the_stored_ciphertext(self) -> None:
    text = deduction_text(rut_invoice(deduction_personnummer_encrypted=encrypt_personnummer("199001012385"), deduction_personnummer_last4="2385"))
    assert "Underlag för skattereduktion" in text
    assert "19900101-XXXX" in text
    assert "XXXXXXXX-2385" not in text
    assert "2385" not in text

  def test_prints_an_already_masked_value_passed_by_the_caller(self) -> None:
    assert "19850716-XXXX" in deduction_text(rut_invoice(deduction_personnummer_masked="19850716-XXXX"))

  def test_omits_the_personnummer_row_and_still_renders_the_box_when_the_ciphertext_cannot_be_read(self) -> None:
    text = deduction_text(rut_invoice(deduction_personnummer_encrypted="deadbeef" * 10, deduction_personnummer_last4="2385"))
    assert "Underlag för skattereduktion" in text
    assert "Personnummer" not in text
    assert "2385" not in text

  def test_never_falls_back_to_the_last_four_digits_alone(self) -> None:
    text = deduction_text(rut_invoice(deduction_personnummer_last4="2385"))
    assert "Personnummer" not in text
    assert "2385" not in text


class TestDeductionBoxFakturamodellen:
  """#3385: under fakturamodellen the seller requests the payout from Skatteverket once the buyer has paid their
  share; the invoice also states the total incl. moms next to the reduction."""

  def test_says_the_seller_requests_the_payout_never_the_buyer(self) -> None:
    text = deduction_text(rut_invoice())
    assert "Säljaren begär utbetalningen från Skatteverket när köparen har betalat sin del (fakturamodellen)." in text
    assert "Köparen ansöker" not in text

  def test_says_the_same_on_an_english_invoice(self) -> None:
    text = deduction_text(rut_invoice(), "en")
    assert "The seller requests the payout from Skatteverket once the customer has paid their share (fakturamodellen)." in text
    assert "The customer claims the deduction" not in text

  def test_prints_the_total_incl_moms_before_the_reduction_and_the_amount_to_pay(self) -> None:
    lines = deduction_text(rut_invoice()).split("\n")
    total = lines.index("Totalt inkl. moms")
    reduction = lines.index("Skattereduktion ROT/RUT")
    to_pay = lines.index("Att betala")
    assert lines[total + 1].replace(" ", " ") == "2 500,00"
    assert reduction > total
    assert to_pay > reduction
    assert "Total incl. VAT" in deduction_text(rut_invoice(), "en")


# ── pdf-template-quote.test.ts ───────────────────────────────────────────────────────────────────────────────────

QUOTE_COMPANY = make_company_settings(
  email="offert@example.test",
  phone="08-000 00 00",
  bank_name="SEB",
  clearing_number="5000",
  account_number="1234567",
  bankgiro="123-4567",
  invoice_show_bankgiro=True,
  invoice_show_ocr=True,
)


def quote_text(invoice: dict[str, Any], language: str = "sv") -> str:
  items = [{**OCR_ITEMS[0], "invoice_id": "quote-1", "created_at": "2026-09-02T00:00:00Z"}]
  return tree_text(pdf_props(invoice, make_customer(language=language), items, QUOTE_COMPANY, payment_qr=None))


def quote(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "id": "quote-1",
      "status": "sent",
      "document_type": "quote",
      "invoice_number": "OF-001",
      "invoice_date": "2026-09-02",
      "due_date": "2026-10-02",
      "valid_until": "2026-10-02",
      "quote_status": "open",
      "total": 12500,
      "payment_link_url": "https://buy.stripe.com/test_quote",
      **overrides,
    }
  )


class TestQuotePdfSv:
  def test_is_titled_offert_with_offertdatum_and_giltig_till_instead_of_invoice_dates(self) -> None:
    text = quote_text(quote())
    assert "OFFERT" in text
    assert "PROFORMAFAKTURA" not in text
    assert "Offertdatum" in text
    assert "Giltig till" in text
    assert "2026-10-02" in text
    assert "Fakturadatum" not in text
    assert "Förfallodatum" not in text

  def test_carries_the_quote_notice_and_no_payment_information(self) -> None:
    text = quote_text(quote())
    assert "Detta är en offert och utgör ingen faktura eller betalningsanmodan." in text
    for absent in ("Betalningsinformation", "Bankgiro:", "OCR", "Swish", "buy.stripe.com", "Betala online"):
      assert absent not in text

  def test_closes_with_the_quote_area_summa_giltig_till_and_who_to_ask_no_payment_rows(self) -> None:
    text = quote_text(quote(our_reference="Anna Säljare"))
    for present in ("Offert", "Kontakt", "Anna Säljare", "offert@example.test", "08-000 00 00"):
      assert present in text
    assert "Att betala" not in text
    assert "Meddelande" not in text

  def test_still_renders_the_vat_lines_like_a_proforma(self) -> None:
    text = quote_text(quote())
    assert "Moms 25%" in text
    assert "2 500,00" in text
    assert "12 500,00 SEK" in text

  def test_labels_the_grand_total_summa_never_att_betala(self) -> None:
    text = quote_text(quote())
    assert "Summa" in text
    assert "Att betala" not in text
    assert "Att kreditera" not in text

  def test_never_carries_a_paid_state_even_if_the_row_says_paid(self) -> None:
    text = quote_text(quote(status="paid", paid_amount=12500, paid_at="2026-09-10T00:00:00Z"))
    assert "BETALD" not in text
    assert "Betalt:" not in text

  def test_falls_back_to_due_date_when_valid_until_is_missing_on_an_older_row(self) -> None:
    text = quote_text(quote(valid_until=None, due_date="2026-10-15"))
    assert "Giltig till" in text
    assert "2026-10-15" in text


class TestQuotePdfEn:
  def test_is_titled_quote_with_quote_date_and_valid_until_the_notice_and_no_payment_box(self) -> None:
    text = quote_text(quote(), "en")
    for present in ("QUOTE", "Quote date", "Valid until", "This is a quote and is not an invoice or a request for payment."):
      assert present in text
    for absent in ("PROFORMA INVOICE", "Invoice date", "Due date", "Payment information", "Pay online"):
      assert absent not in text

  def test_labels_the_grand_total_total_never_total_due(self) -> None:
    text = quote_text(quote(), "en")
    assert "Total" in text
    assert "Total due" not in text
    assert "To credit" not in text
