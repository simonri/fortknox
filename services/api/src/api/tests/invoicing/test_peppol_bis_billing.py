"""Port of src/lib/invoices/__tests__/peppol-bis-billing.test.ts (53), of peppol-lines.test.ts (3), and of
delivery-address.test.ts's Peppol group (3): the BIS Billing 3 preflight and the UBL it
renders (ported early by invoicing.api.01). The byte-for-byte pin is tests/parity/invoicing; these are the TS's named
scenarios. The luhn and IBAN/BIC validators are purchasing stubs, run as their TS behavior (the invoicing conftest)."""

import base64
import re
from typing import Any

import pytest
from api.invoices.delivery_address import InvoiceDeliveryAddress
from api.invoices.line_amounts import compute_line_amounts, compute_line_vat
from api.invoices.peppol_bis_billing import (
  PEPPOL_BIS_BILLING_CUSTOMIZATION_ID,
  PEPPOL_BIS_BILLING_PROFILE_ID,
  PEPPOL_PREVIEW_INVOICE_NUMBER,
  generate_peppol_bis_billing_invoice,
  is_peppol_preview_xml,
  peppol_attachment_issues,
  render_delivery,
)
from api.invoices.peppol_lines import count_text_rows_left_out_of_peppol, is_peppol_invoice_line
from api.mailer.service import EmailAttachment
from api.money import round_ore_double
from api.tests.invoicing.owner_fakes import generate_ocr_reference


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Rådgivning",
    "quantity": 2,
    "unit": "tim",
    "unit_price": 100,
    "line_total": 200,
    "vat_rate": 25,
    "vat_amount": 50,
    **overrides,
  }


def make_valid_input() -> dict[str, Any]:
  customer = {
    "name": "Kund & Partner AB",
    "customer_type": "swedish_business",
    "email": "kontakt@test.se",
    "phone": None,
    "address_line1": "Storgatan 1",
    "address_line2": None,
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "org_number": "556677-8899",
    "vat_number": "SE556677889901",
  }
  company = {
    "company_name": "Säljare <Sverige> AB",
    "entity_type": "aktiebolag",
    "org_number": "556016-0680",
    "vat_number": "SE556016068001",
    "bankgiro": "991-2346",
    "plusgiro": None,
    "iban": None,
    "bic": None,
    "ore_rounding": True,
    "address_line1": "Testgatan 1",
    "address_line2": None,
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "phone": None,
    "email": None,
    "f_skatt": True,
    "vat_registered": True,
  }
  items = [
    make_item(),
    make_item(id="item-2", sort_order=1, description="Lunch", quantity=1, unit="st", unit_price=100, line_total=100, vat_rate=12, vat_amount=12),
  ]
  invoice = {
    "id": "invoice-1",
    "invoice_number": "F-2026-42",
    "invoice_date": "2026-08-13",
    "due_date": "2026-09-12",
    "delivery_date": "2026-08-12",
    "status": "sent",
    "currency": "SEK",
    "subtotal": 300,
    "vat_amount": 62,
    "total": 362,
    "remaining_amount": 362,
    "ore_rounding": None,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "your_reference": "REF & 42",
    "notes": "Tack <igen>",
    "credited_invoice_id": None,
    "document_type": "invoice",
  }
  return {"invoice": invoice, "customer": customer, "company": company, "items": items}


def generate(case: dict[str, Any], attachments: tuple[EmailAttachment, ...] = (), *, preview: bool = False) -> dict[str, Any]:
  return generate_peppol_bis_billing_invoice(case["invoice"], case["customer"], case["items"], case["company"], attachments, preview=preview)


def codes(result: dict[str, Any]) -> list[str]:
  assert result["ok"] is False
  return [i["code"] for i in result["issues"]]


def ok_xml(result: dict[str, Any]) -> str:
  assert result["ok"] is True, result.get("issues")
  return result["xml"]


def per_line_rounding_input(lines: list[tuple[float, int]]) -> dict[str, Any]:
  case = make_valid_input()
  case["items"] = [
    make_item(
      id=f"item-{i + 1}",
      sort_order=i,
      quantity=1,
      unit="st",
      unit_price=price,
      line_total=price,
      vat_rate=rate,
      vat_amount=compute_line_vat(price, rate),
    )
    for i, (price, rate) in enumerate(lines)
  ]
  subtotal = 0.0
  vat = 0.0
  for item in case["items"]:
    subtotal = round_ore_double(subtotal + item["line_total"])
    vat = round_ore_double(vat + item["vat_amount"])
  total = round_ore_double(subtotal + vat)
  case["invoice"] |= {"subtotal": subtotal, "vat_amount": vat, "total": total, "remaining_amount": total, "ore_rounding": False}
  return case


def payment_means(xml: str) -> str:
  end = "</cac:PaymentMeans>"
  return xml[xml.index("<cac:PaymentMeans>") : xml.index(end) + len(end)]


class TestGeneratePeppolBisBillingInvoice:
  def test_prints_the_same_payee_as_the_pdf_the_resolved_sek_payment_account(self) -> None:
    case = make_valid_input()
    case["company"]["invoice_payment_accounts"] = {
      "SEK": dict.fromkeys(("bank_name", "clearing_number", "account_number", "plusgiro", "swish", "iban", "bic", "bank_code", "foreign_account_number"))
      | {"bankgiro": "5050-1055"}
    }
    xml = ok_xml(generate(case))
    assert "<cbc:ID>50501055</cbc:ID>" in xml
    assert "9912346" not in xml

  def test_generates_a_swedish_peppol_bis_billing_3_invoice_with_reconciled_vat_groups(self) -> None:
    result = generate(make_valid_input())
    xml = ok_xml(result)
    assert result["filename"] == "peppol-invoice-F-2026-42.xml"
    for fragment in (
      f"<cbc:CustomizationID>{PEPPOL_BIS_BILLING_CUSTOMIZATION_ID}</cbc:CustomizationID>",
      f"<cbc:ProfileID>{PEPPOL_BIS_BILLING_PROFILE_ID}</cbc:ProfileID>",
      '<cbc:EndpointID schemeID="0007">5560160680</cbc:EndpointID>',
      '<cbc:EndpointID schemeID="0007">5566778899</cbc:EndpointID>',
      "<cbc:CompanyID>Godkänd för F-skatt</cbc:CompanyID>",
      "<cbc:PaymentMeansCode>30</cbc:PaymentMeansCode>",
      "<cbc:ID>SE:BANKGIRO</cbc:ID>",
      '<cbc:TaxableAmount currencyID="SEK">100.00</cbc:TaxableAmount>',
      '<cbc:TaxableAmount currencyID="SEK">200.00</cbc:TaxableAmount>',
      '<cbc:TaxAmount currencyID="SEK">62.00</cbc:TaxAmount>',
      '<cbc:PayableAmount currencyID="SEK">362.00</cbc:PayableAmount>',
      '<cbc:InvoicedQuantity unitCode="HUR">2</cbc:InvoicedQuantity>',
    ):
      assert fragment in xml

  def test_escapes_user_controlled_xml_values_without_damaging_swedish_text(self) -> None:
    xml = ok_xml(generate(make_valid_input()))
    assert "<cbc:RegistrationName>Säljare &lt;Sverige&gt; AB</cbc:RegistrationName>" in xml
    assert "<cbc:RegistrationName>Kund &amp; Partner AB</cbc:RegistrationName>" in xml
    assert "<cbc:BuyerReference>REF &amp; 42</cbc:BuyerReference>" in xml
    assert "<cbc:Note>Tack &lt;igen&gt;</cbc:Note>" in xml

  def test_expresses_oresavrundning_as_payable_rounding_amount(self) -> None:
    case = make_valid_input()
    case["items"] = [make_item(quantity=1, unit_price=80.4, line_total=80.4, vat_amount=20.1)]
    case["invoice"] |= {"subtotal": 80.4, "vat_amount": 20.1, "total": 100.5, "remaining_amount": 101}
    xml = ok_xml(generate(case))
    assert '<cbc:TaxInclusiveAmount currencyID="SEK">100.50</cbc:TaxInclusiveAmount>' in xml
    assert '<cbc:PayableRoundingAmount currencyID="SEK">0.50</cbc:PayableRoundingAmount>' in xml
    assert '<cbc:PayableAmount currencyID="SEK">101.00</cbc:PayableAmount>' in xml

  def test_rejects_invoice_data_outside_the_supported_profile(self) -> None:
    case = make_valid_input()
    case["invoice"] |= {"invoice_number": None, "currency": "EUR", "your_reference": None, "deduction_total": 10}
    case["customer"]["customer_type"] = "individual"
    case["company"]["bankgiro"] = None
    case["items"] = [make_item(unit="paket", vat_rate=0, vat_amount=0)]
    assert set(codes(generate(case))) >= {
      "INVOICE_NUMBER_REQUIRED",
      "CURRENCY_UNSUPPORTED",
      "BUYER_REFERENCE_REQUIRED",
      "DEDUCTION_UNSUPPORTED",
      "BUYER_TYPE_UNSUPPORTED",
      "PAYMENT_ACCOUNT_REQUIRED",
      "UNIT_UNSUPPORTED",
      "VAT_RATE_UNSUPPORTED",
    }

  def test_exports_per_line_vat_rounding_as_bt_114_instead_of_rejecting_it(self) -> None:
    case = per_line_rounding_input([(99.99, 25)] * 3)
    assert (case["invoice"]["vat_amount"], case["invoice"]["total"]) == (75, 374.97)
    xml = ok_xml(generate(case))
    assert '<cbc:TaxExclusiveAmount currencyID="SEK">299.97</cbc:TaxExclusiveAmount>' in xml
    assert '<cbc:TaxAmount currencyID="SEK">74.99</cbc:TaxAmount>' in xml
    assert '<cbc:TaxInclusiveAmount currencyID="SEK">374.96</cbc:TaxInclusiveAmount>' in xml
    assert '<cbc:PayableRoundingAmount currencyID="SEK">0.01</cbc:PayableRoundingAmount>' in xml
    assert '<cbc:PayableAmount currencyID="SEK">374.97</cbc:PayableAmount>' in xml

  def test_nets_the_per_line_rounding_delta_across_several_vat_categories(self) -> None:
    case = per_line_rounding_input([(99.99, 25)] * 3 + [(99.9, 12)] * 3)
    assert case["invoice"]["total"] == 710.64
    xml = ok_xml(generate(case))
    for fragment in (
      '<cbc:TaxableAmount currencyID="SEK">299.70</cbc:TaxableAmount>',
      '<cbc:TaxAmount currencyID="SEK">35.96</cbc:TaxAmount>',
      '<cbc:TaxAmount currencyID="SEK">74.99</cbc:TaxAmount>',
      '<cbc:TaxAmount currencyID="SEK">110.95</cbc:TaxAmount>',
      '<cbc:TaxInclusiveAmount currencyID="SEK">710.62</cbc:TaxInclusiveAmount>',
      '<cbc:PayableRoundingAmount currencyID="SEK">0.02</cbc:PayableRoundingAmount>',
      '<cbc:PayableAmount currencyID="SEK">710.64</cbc:PayableAmount>',
    ):
      assert fragment in xml

  def test_accepts_per_line_rounding_that_accumulates_over_many_lines(self) -> None:
    xml = ok_xml(generate(per_line_rounding_input([(99.99, 25)] * 10)))
    assert '<cbc:TaxInclusiveAmount currencyID="SEK">1249.88</cbc:TaxInclusiveAmount>' in xml
    assert '<cbc:PayableRoundingAmount currencyID="SEK">0.02</cbc:PayableRoundingAmount>' in xml
    assert '<cbc:PayableAmount currencyID="SEK">1249.90</cbc:PayableAmount>' in xml

  def test_carries_a_negative_per_line_rounding_delta_as_a_negative_bt_114(self) -> None:
    case = per_line_rounding_input([(0.01, 25), (0.01, 25)])
    assert case["invoice"]["vat_amount"] == 0
    xml = ok_xml(generate(case))
    assert '<cbc:TaxInclusiveAmount currencyID="SEK">0.03</cbc:TaxInclusiveAmount>' in xml
    assert '<cbc:PayableRoundingAmount currencyID="SEK">-0.01</cbc:PayableRoundingAmount>' in xml
    assert '<cbc:PayableAmount currencyID="SEK">0.02</cbc:PayableAmount>' in xml

  def test_rejects_vat_amounts_that_are_wrong_rather_than_merely_rounded_per_line(self) -> None:
    case = make_valid_input()
    case["items"] = [make_item(vat_amount=51), case["items"][1]]
    case["invoice"] |= {"vat_amount": 63, "total": 363, "remaining_amount": 363}
    assert set(codes(generate(case))) >= {"LINE_VAT_MISMATCH", "VAT_ROUNDING_MISMATCH"}

  def test_rejects_invoice_totals_that_do_not_reconcile_to_the_emitted_lines(self) -> None:
    case = make_valid_input()
    case["invoice"]["total"] = 999
    assert "INVOICE_TOTALS_MISMATCH" in codes(generate(case))

  def test_requires_the_seller_registered_vat_identifier_instead_of_deriving_one(self) -> None:
    case = make_valid_input()
    case["company"]["vat_number"] = None
    assert "SUPPLIER_VAT_NUMBER_REQUIRED" in codes(generate(case))

  def test_validates_a_swedish_vat_identifier_without_assuming_it_is_derived_from_the_org_number(self) -> None:
    case = make_valid_input()
    case["company"]["vat_number"] = "SE123456789012"
    assert "<cbc:CompanyID>SE123456789012</cbc:CompanyID>" in ok_xml(generate(case))

  def test_rejects_a_malformed_swedish_seller_vat_identifier(self) -> None:
    case = make_valid_input()
    case["company"]["vat_number"] = "SE5560160680"
    assert "SUPPLIER_VAT_NUMBER_INVALID" in codes(generate(case))

  def test_accepts_the_12_digit_organization_number_form_used_by_swedish_systems(self) -> None:
    case = make_valid_input()
    case["company"]["org_number"] = "165560160680"
    assert '<cbc:EndpointID schemeID="0007">5560160680</cbc:EndpointID>' in ok_xml(generate(case))

  def test_rejects_a_sole_trader_until_a_non_personal_gln_participant_id_can_be_configured(self) -> None:
    case = make_valid_input()
    case["company"] |= {"entity_type": "enskild_firma", "org_number": "800101-1231"}
    assert set(codes(generate(case))) >= {"SUPPLIER_ENTITY_TYPE_UNSUPPORTED", "SUPPLIER_PARTICIPANT_IDENTIFIER_UNSUPPORTED"}

  def test_accepts_an_ideell_forening_with_an_organisationsnummer_as_supplier(self) -> None:
    case = make_valid_input()
    case["company"]["entity_type"] = "ideell_forening"
    result = generate(case)
    if not result["ok"]:
      assert "SUPPLIER_ENTITY_TYPE_UNSUPPORTED" not in codes(result)

  def test_accepts_an_ekonomisk_forening_as_supplier(self) -> None:
    case = make_valid_input()
    case["company"]["entity_type"] = "ekonomisk_forening"
    assert 'schemeID="0007"' in ok_xml(generate(case))

  def test_rejects_a_personnummer_only_buyer_instead_of_labeling_it_as_scheme_0007(self) -> None:
    case = make_valid_input()
    case["customer"]["org_number"] = "800101-1231"
    assert "BUYER_PARTICIPANT_IDENTIFIER_UNSUPPORTED" in codes(generate(case))

  def test_carries_a_deduction_as_a_negative_quantity_and_an_information_row_as_0_x_0(self) -> None:
    """#3553."""
    case = make_valid_input()
    case["items"] = [
      make_item(quantity=4, unit_price=1000, line_total=4000, vat_amount=1000),
      make_item(id="item-2", sort_order=1, description="Återförda timmar", quantity=-2, unit_price=1000, line_total=-2000, vat_amount=-500),
      make_item(id="item-3", sort_order=2, description="Period: oktober 2026", quantity=0, unit_price=0, line_total=0, vat_amount=0),
    ]
    case["invoice"] |= {"subtotal": 2000, "vat_amount": 500, "total": 2500, "remaining_amount": 2500}
    xml = ok_xml(generate(case))
    assert '<cbc:InvoicedQuantity unitCode="HUR">-2</cbc:InvoicedQuantity>' in xml
    assert '<cbc:LineExtensionAmount currencyID="SEK">-2000.00</cbc:LineExtensionAmount>' in xml
    assert '<cbc:InvoicedQuantity unitCode="HUR">0</cbc:InvoicedQuantity>' in xml
    assert '<cbc:PayableAmount currencyID="SEK">2500.00</cbc:PayableAmount>' in xml

  def test_still_refuses_a_negative_item_price_which_br_27_forbids(self) -> None:
    case = make_valid_input()
    case["items"] = [make_item(quantity=1, unit_price=-100, line_total=-100, vat_amount=-25)]
    case["invoice"] |= {"subtotal": -100, "vat_amount": -25, "total": -125, "remaining_amount": -125}
    assert "INVOICE_LINE_INVALID" in codes(generate(case))

  def test_accepts_a_half_ore_vat_line_exactly_as_the_invoice_builder_stores_it(self) -> None:
    """crm#1343: 5713 st x 0,10 kr at 25 %. The builder stores compute_line_amounts' net and compute_line_vat of it."""
    case = make_valid_input()
    net = compute_line_amounts(5713, 0.1).net
    vat = compute_line_vat(net, 25)
    assert vat == 142.83
    case["items"] = [make_item(description="Etikett", quantity=5713, unit="st", unit_price=0.1, line_total=net, vat_amount=vat)]
    case["invoice"] |= {"subtotal": net, "vat_amount": vat, "total": round_ore_double(net + vat), "ore_rounding": False}
    ok_xml(generate(case))

  def test_still_flags_the_142_82_the_old_rounding_stored_on_that_line(self) -> None:
    case = per_line_rounding_input([(571.3, 25)])
    case["items"][0]["vat_amount"] = 142.82
    case["invoice"] |= {"vat_amount": 142.82, "total": 714.12, "remaining_amount": 714.12}
    assert "LINE_VAT_MISMATCH" in codes(generate(case))

  def test_sends_your_reference_as_bt_10_and_invoice_marking_as_bt_13(self) -> None:
    case = make_valid_input()
    case["invoice"]["invoice_marking"] = "PO & 4711"
    expected = [
      "  <cbc:BuyerReference>REF &amp; 42</cbc:BuyerReference>",
      "  <cac:OrderReference>",
      "    <cbc:ID>PO &amp; 4711</cbc:ID>",
      "  </cac:OrderReference>",
      "  <cac:AccountingSupplierParty>",
    ]
    assert "\n".join(expected) in ok_xml(generate(case))

  def test_leaves_out_exactly_the_text_rows_the_send_dialog_warns_about_and_keeps_the_note(self) -> None:
    case = make_valid_input()
    first, second = case["items"]
    case["items"] = [
      make_item(id="text-1", sort_order=0, line_type="text", description="Avser projekt Norrland"),
      {**first, "sort_order": 1},
      make_item(id="text-2", sort_order=2, line_type="text", description=" "),
      {**second, "sort_order": 3},
    ]
    xml = ok_xml(generate(case))
    assert "Avser projekt Norrland" not in xml
    assert xml.count("<cac:InvoiceLine>") == 2
    assert "<cbc:Note>Tack &lt;igen&gt;</cbc:Note>" in xml
    assert count_text_rows_left_out_of_peppol(case["items"]) == 1

  def test_omits_bt_13_when_there_is_no_invoice_marking(self) -> None:
    assert "<cac:OrderReference>" not in ok_xml(generate(make_valid_input()))

  def test_falls_back_to_invoice_marking_for_bt_10_when_there_is_no_your_reference(self) -> None:
    case = make_valid_input()
    case["invoice"] |= {"your_reference": None, "invoice_marking": "PO-2026-17"}
    xml = ok_xml(generate(case))
    assert "<cbc:BuyerReference>PO-2026-17</cbc:BuyerReference>" in xml
    assert "<cac:OrderReference>\n    <cbc:ID>PO-2026-17</cbc:ID>" in xml

  def test_sends_the_er_referens_the_invoice_was_issued_with_as_bt_10_only_never_the_card_or_bt_19(self) -> None:
    """crm#1200: a later change to the customer card must not reach an issued invoice; BT-19 stays unset."""
    case = make_valid_input()
    case["customer"]["invoice_reference"] = "KST 5520"
    case["invoice"]["your_reference"] = "KST 4410"
    xml = ok_xml(generate(case))
    assert "<cbc:BuyerReference>KST 4410</cbc:BuyerReference>" in xml
    assert "KST 5520" not in xml
    assert "AccountingCost" not in xml

  def test_renders_a_per_line_discount_as_a_bg_27_allowance_with_net_line_extension_amount(self) -> None:
    case = make_valid_input()
    case["items"] = [make_item(discount_percent=10, line_total=180, vat_amount=45)]
    case["invoice"] |= {"subtotal": 180, "vat_amount": 45, "total": 225, "remaining_amount": 225}
    xml = ok_xml(generate(case))
    for fragment in (
      '<cbc:LineExtensionAmount currencyID="SEK">180.00</cbc:LineExtensionAmount>',
      "<cbc:ChargeIndicator>false</cbc:ChargeIndicator>",
      "<cbc:AllowanceChargeReasonCode>95</cbc:AllowanceChargeReasonCode>",
      "<cbc:MultiplierFactorNumeric>10</cbc:MultiplierFactorNumeric>",
      '<cbc:Amount currencyID="SEK">20.00</cbc:Amount>',
      '<cbc:BaseAmount currencyID="SEK">200.00</cbc:BaseAmount>',
      '<cbc:PriceAmount currencyID="SEK">100</cbc:PriceAmount>',
    ):
      assert fragment in xml

  def test_rejects_a_discounted_line_whose_stored_total_is_not_net_of_the_discount(self) -> None:
    case = make_valid_input()
    case["items"] = [make_item(discount_percent=10, line_total=200, vat_amount=50)]
    assert "LINE_TOTAL_MISMATCH" in codes(generate(case))

  def test_rejects_credit_notes_and_self_billed_invoices_in_the_generation_layer(self) -> None:
    for overrides in ({"credited_invoice_id": "22222222-2222-4222-8222-222222222222"}, {"total": -500}, {"is_self_billed": True}):
      case = make_valid_input()
      case["invoice"] |= overrides
      assert "DOCUMENT_TYPE_UNSUPPORTED" in codes(generate(case))


IBAN = "SE4550000000058398257466"
ENSKILD_FIRMA_GLN_SV = (
  "Enskild firma har ägarens personnummer som organisationsnummer och behöver därför ett separat GLN som Peppol-identifierare. GLN kan inte konfigureras ännu."
)


class TestPayeePrecedence:
  def test_pays_to_the_iban_with_the_bic_as_bt_86_when_the_company_has_no_bankgiro_or_plusgiro(self) -> None:
    case = make_valid_input()
    case["company"] |= {"bankgiro": None, "iban": "se45 5000 0000 0583 9825 7466", "bic": "ESSESESS"}
    assert payment_means(ok_xml(generate(case))) == "\n".join(
      [
        "<cac:PaymentMeans>",
        "    <cbc:PaymentMeansCode>30</cbc:PaymentMeansCode>",
        f"    <cbc:PaymentID>{generate_ocr_reference('F-2026-42')}</cbc:PaymentID>",
        "    <cac:PayeeFinancialAccount>",
        f"      <cbc:ID>{IBAN}</cbc:ID>",
        "      <cac:FinancialInstitutionBranch>",
        "        <cbc:ID>ESSESESS</cbc:ID>",
        "      </cac:FinancialInstitutionBranch>",
        "    </cac:PayeeFinancialAccount>",
        "  </cac:PaymentMeans>",
      ]
    )

  def test_leaves_out_financial_institution_branch_for_an_iban_without_a_valid_bic(self) -> None:
    for bic in (None, "ESSE"):
      case = make_valid_input()
      case["company"] |= {"bankgiro": None, "iban": IBAN, "bic": bic}
      means = payment_means(ok_xml(generate(case)))
      assert f"<cbc:ID>{IBAN}</cbc:ID>" in means
      assert "<cbc:PaymentMeansCode>30</cbc:PaymentMeansCode>" in means
      assert "FinancialInstitutionBranch" not in means

  def test_prefers_the_bankgiro_over_an_iban(self) -> None:
    case = make_valid_input()
    case["company"] |= {"iban": IBAN, "bic": "ESSESESS"}
    xml = ok_xml(generate(case))
    assert "<cbc:ID>9912346</cbc:ID>" in payment_means(xml)
    assert "<cbc:ID>SE:BANKGIRO</cbc:ID>" in payment_means(xml)
    assert IBAN not in xml
    assert "ESSESESS" not in xml

  def test_writes_the_payment_id_with_bankgirots_length_digit_when_the_companys_ocr_carries_one(self) -> None:
    case = make_valid_input()
    case["company"]["invoice_ocr_length_digit"] = True
    means = payment_means(ok_xml(generate(case)))
    # F-2026-42: eight digits in all, so length digit 8, then the check digit.
    assert "<cbc:PaymentID>20264289</cbc:PaymentID>" in means
    assert "<cbc:ID>SE:BANKGIRO</cbc:ID>" in means

  def test_prefers_the_plusgiro_over_an_iban(self) -> None:
    case = make_valid_input()
    case["company"] |= {"bankgiro": None, "plusgiro": "4567-4", "iban": IBAN, "bic": "ESSESESS"}
    xml = ok_xml(generate(case))
    assert "<cbc:ID>45674</cbc:ID>" in payment_means(xml)
    assert "<cbc:ID>SE:PLUSGIRO</cbc:ID>" in payment_means(xml)
    assert IBAN not in xml

  def test_falls_through_a_bankgiro_that_fails_its_check_digit_to_the_iban(self) -> None:
    case = make_valid_input()
    case["company"] |= {"bankgiro": "991-2345", "iban": IBAN, "bic": None}
    xml = ok_xml(generate(case))
    assert f"<cbc:ID>{IBAN}</cbc:ID>" in payment_means(xml)
    assert "SE:BANKGIRO" not in xml

  def test_refuses_an_iban_that_fails_its_checksum_when_there_is_no_giro_to_fall_back_on(self) -> None:
    case = make_valid_input()
    case["company"] |= {"bankgiro": None, "iban": "SE4550000000058398257467", "bic": "ESSESESS"}
    result = generate(case)
    [issue] = [i for i in result["issues"] if i["code"] == "PAYMENT_ACCOUNT_REQUIRED"]
    assert issue["messageSv"] == "Ett giltigt Bankgiro, Plusgiro eller IBAN krävs för svensk Peppol-export."
    assert issue["messageEn"] == "A valid Bankgiro, Plusgiro or IBAN is required for Swedish Peppol export."


class TestSenderLegalForm:
  @pytest.mark.parametrize(
    ("form", "org_number", "vat_number"), [("ideell_forening", "802002-1237", "SE802002123701"), ("ekonomisk_forening", "769600-1234", "SE769600123401")]
  )
  def test_lets_a_form_send_under_its_organisationsnummer(self, form: str, org_number: str, vat_number: str) -> None:
    case = make_valid_input()
    case["company"] |= {"entity_type": form, "org_number": org_number, "vat_number": vat_number}
    result = generate(case)
    ok_xml(result)
    assert result["sender"] == {"scheme": "0007", "identifier": org_number.replace("-", "")}

  def test_refuses_an_enskild_firma_with_the_gln_explanation(self) -> None:
    case = make_valid_input()
    case["company"] |= {"entity_type": "enskild_firma", "org_number": "800101-1231"}
    result = generate(case)
    [issue] = [i for i in result["issues"] if i["code"] == "SUPPLIER_ENTITY_TYPE_UNSUPPORTED"]
    assert issue["messageSv"] == ENSKILD_FIRMA_GLN_SV
    assert "personal identity number as its organisation number, so it needs a separate GLN" in issue["messageEn"]
    text = f"{issue['messageSv']} {issue['messageEn']}".lower()
    assert "aktiebolag" not in text and "limited compan" not in text


class TestArticleNumber:
  """crm#1084: the article number frozen on the line travels as BT-155 when the company prints article numbers."""

  def article_input(self, show: bool | None) -> dict[str, Any]:
    case = make_valid_input()
    case["company"]["invoice_show_article_number"] = show
    case["items"][0] |= {"article_id": "art-1", "article_number": "A-<100>"}
    case["items"][1] |= {"article_id": None, "article_number": None}
    return case

  def test_sends_the_number_as_sellers_item_identification_after_name_and_before_classified_tax_category(self) -> None:
    xml = ok_xml(generate(self.article_input(True)))
    line = xml[xml.index("<cac:InvoiceLine>") : xml.index("</cac:InvoiceLine>")]
    assert "<cac:SellersItemIdentification>\n        <cbc:ID>A-&lt;100&gt;</cbc:ID>\n      </cac:SellersItemIdentification>" in line
    assert line.index("<cbc:Name>") < line.index("<cac:SellersItemIdentification>") < line.index("<cac:ClassifiedTaxCategory>")
    # The free-text line carries none.
    assert xml.count("<cac:SellersItemIdentification>") == 1

  def test_sends_no_seller_item_identifier_while_the_setting_is_off(self) -> None:
    for setting in (False, None):
      assert "SellersItemIdentification" not in ok_xml(generate(self.article_input(setting)))


MB = 1024 * 1024


def pdf(filename: str, size: int = 32) -> EmailAttachment:
  return EmailAttachment(filename=filename, content=b"%PDF-1.7\n".ljust(size), content_type="application/pdf")


class TestEmbeddedAttachments:
  """crm#1545."""

  def test_embeds_each_pdf_between_the_order_reference_and_the_seller_in_order(self) -> None:
    case = make_valid_input()
    case["invoice"]["invoice_marking"] = "PO 4711"
    first, second = pdf("Tidrapport <oktober>.pdf"), pdf("Dagbok.pdf")
    xml = ok_xml(generate(case, (first, second)))
    name = "Tidrapport &lt;oktober&gt;.pdf"
    encoded = base64.b64encode(first.content).decode()
    expected = [
      "  </cac:OrderReference>",
      "  <cac:AdditionalDocumentReference>",
      f"    <cbc:ID>{name}</cbc:ID>",
      "    <cac:Attachment>",
      f'      <cbc:EmbeddedDocumentBinaryObject mimeCode="application/pdf" filename="{name}">{encoded}</cbc:EmbeddedDocumentBinaryObject>',
      "    </cac:Attachment>",
      "  </cac:AdditionalDocumentReference>",
      "  <cac:AdditionalDocumentReference>",
      "    <cbc:ID>Dagbok.pdf</cbc:ID>",
    ]
    assert "\n".join(expected) in xml
    assert xml.index("Dagbok.pdf") < xml.index("<cac:AccountingSupplierParty>")
    # No DocumentTypeCode: in BIS Billing 3 it marks an invoiced object (BT-18), not an attachment.
    assert "DocumentTypeCode" not in xml
    # The invoice number stays the document's first cbc:ID (the transport reads it from there).
    match = re.search(r"<cbc:ID>([^<]+)</cbc:ID>", xml)
    assert match is not None and match.group(1) == "F-2026-42"

  def test_emits_no_additional_document_reference_without_attachments(self) -> None:
    assert "AdditionalDocumentReference" not in ok_xml(generate(make_valid_input()))

  def test_refuses_a_file_that_is_not_a_pdf_with_a_swedish_message_naming_it(self) -> None:
    result = generate(make_valid_input(), (pdf("ok.pdf"), EmailAttachment(filename="bild.png", content=b"png", content_type="image/png")))
    assert codes(result) == ["PEPPOL_ATTACHMENT_NOT_PDF"]
    [issue] = result["issues"]
    assert issue["field"] == "attachments[1]"
    assert "bild.png är ingen PDF" in issue["messageSv"]

  def test_accepts_exactly_5_mb_of_files_and_refuses_one_byte_more_in_swedish(self) -> None:
    ok_xml(generate(make_valid_input(), (pdf("a.pdf", 3 * MB), pdf("b.pdf", 2 * MB))))
    over = generate(make_valid_input(), (pdf("a.pdf", 3 * MB), pdf("b.pdf", 2 * MB + 1)))
    assert codes(over) == ["PEPPOL_ATTACHMENTS_TOO_LARGE"]
    assert "Bilagorna är 5 MB och får vara högst 5 MB tillsammans via Peppol" in over["issues"][0]["messageSv"]

  def test_judges_stored_metadata_the_same_way_a_missing_type_is_not_a_pdf(self) -> None:
    assert peppol_attachment_issues([("a.pdf", "application/pdf", 10)]) == []
    assert [i["code"] for i in peppol_attachment_issues([("a.pdf", None, 10)])] == ["PEPPOL_ATTACHMENT_NOT_PDF"]


class TestDraftPreview:
  """accounted#44."""

  def draft(self) -> dict[str, Any]:
    case = make_valid_input()
    case["invoice"] |= {"status": "draft", "invoice_number": None}
    return case

  def test_still_refuses_a_draft_without_a_number_when_no_preview_is_asked_for(self) -> None:
    assert "INVOICE_NUMBER_REQUIRED" in codes(generate(self.draft()))

  def test_renders_a_draft_with_a_marked_placeholder_number_the_ocr_derived_from_it_and_a_preview_file_name(self) -> None:
    result = generate(self.draft(), preview=True)
    xml = ok_xml(result)
    assert result["preview"] is True
    assert result["filename"] == "peppol-invoice-preview-invoice-1.xml"
    assert f"<cbc:ID>{PEPPOL_PREVIEW_INVOICE_NUMBER}</cbc:ID>" in xml
    assert generate_ocr_reference(PEPPOL_PREVIEW_INVOICE_NUMBER) == "000000"
    assert "<cbc:PaymentID>000000</cbc:PaymentID>" in xml
    assert is_peppol_preview_xml(xml) is True
    # The marker sits between the declaration and the root element.
    declaration, comment, root = xml.split("\n")[:3]
    assert declaration == '<?xml version="1.0" encoding="UTF-8"?>'
    assert re.fullmatch(r"<!-- ACCOUNTED-PEPPOL-PREVIEW: .* -->", comment)
    assert "--" not in comment[4:-3]
    assert root.startswith("<Invoice ")
    # Everything after the marker matches the export of the same invoice numbered with the placeholder.
    numbered = self.draft()
    numbered["invoice"]["invoice_number"] = PEPPOL_PREVIEW_INVOICE_NUMBER
    assert xml.replace(f"{comment}\n", "") == ok_xml(generate(numbered))

  def test_keeps_every_other_preflight_check_on_a_preview(self) -> None:
    case = self.draft()
    case["invoice"] |= {"your_reference": None, "invoice_marking": None}
    assert codes(generate(case, preview=True)) == ["BUYER_REFERENCE_REQUIRED"]

  def test_is_a_no_op_for_an_invoice_that_already_has_its_number(self) -> None:
    preview = generate(make_valid_input(), preview=True)
    assert preview == generate(make_valid_input())
    assert "preview" not in preview
    assert is_peppol_preview_xml(preview["xml"]) is False

  def test_never_reads_user_text_as_the_preview_marker(self) -> None:
    case = make_valid_input()
    case["invoice"]["notes"] = "<!-- ACCOUNTED-PEPPOL-PREVIEW -->"
    assert is_peppol_preview_xml(ok_xml(generate(case))) is False


class TestPeppolLines:
  def test_keeps_product_rows_including_rows_saved_before_line_type_existed_and_drops_text_rows(self) -> None:
    assert [is_peppol_invoice_line(item) for item in ({"line_type": "product"}, {}, {"line_type": "text"})] == [True, True, False]

  def test_counts_text_rows_with_words_in_them_not_blank_spacer_rows_or_product_rows(self) -> None:
    rows = [
      {"line_type": "product", "description": "Rådgivning"},
      {"line_type": "text", "description": "Avser projekt Norrland, vecka 41"},
      {"line_type": "text", "description": "   "},
      {"line_type": "text", "description": "Inköpsorder 4500012345"},
    ]
    assert count_text_rows_left_out_of_peppol(rows) == 2

  def test_is_zero_for_an_invoice_without_text_rows(self) -> None:
    assert count_text_rows_left_out_of_peppol([{"line_type": "product", "description": "Rådgivning"}]) == 0
    assert count_text_rows_left_out_of_peppol([]) == 0


class TestRenderDelivery:
  """BG-13 (crm#1547)."""

  ADDRESS: InvoiceDeliveryAddress = {
    "name": "Exempelbutiken Centrum",
    "address_line1": "Provgatan 12",
    "address_line2": "Lastkaj 3",
    "postal_code": "111 22",
    "city": "Exempelstad",
    "country": None,
  }

  def test_keeps_the_date_only_form_when_there_is_no_address(self) -> None:
    assert (
      render_delivery({"delivery_date": "2026-10-29", "delivery_address": None}, "SE")
      == "  <cac:Delivery><cbc:ActualDeliveryDate>2026-10-29</cbc:ActualDeliveryDate></cac:Delivery>"
    )
    assert render_delivery({"delivery_date": None}, "SE") is None

  def test_carries_the_address_and_the_party_name_in_ubl_order_the_buyer_country_as_the_fallback(self) -> None:
    xml = render_delivery({"delivery_date": "2026-10-29", "delivery_address": {**self.ADDRESS, "name": "A & B"}}, "SE")
    assert xml is not None
    for fragment in (
      "<cbc:StreetName>Provgatan 12</cbc:StreetName>",
      "<cbc:AdditionalStreetName>Lastkaj 3</cbc:AdditionalStreetName>",
      "<cbc:CityName>Exempelstad</cbc:CityName>",
      "<cbc:PostalZone>111 22</cbc:PostalZone>",
      "<cbc:IdentificationCode>SE</cbc:IdentificationCode>",
      "<cbc:Name>A &amp; B</cbc:Name>",
    ):
      assert fragment in xml
    assert xml.index("ActualDeliveryDate") < xml.index("DeliveryLocation") < xml.index("DeliveryParty")

  def test_prefers_the_address_country_then_the_goods_delivery_country_and_leaves_the_address_out_with_no_country(self) -> None:
    norway = render_delivery({"delivery_address": {**self.ADDRESS, "country": "NO"}, "delivery_country": "DE"}, "SE")
    germany = render_delivery({"delivery_address": self.ADDRESS, "delivery_country": "DE"}, "SE")
    name_only = render_delivery({"delivery_address": self.ADDRESS}, None)
    assert norway is not None and ">NO<" in norway
    assert germany is not None and ">DE<" in germany
    assert name_only is not None and "DeliveryLocation" not in name_only
    assert "<cbc:Name>Exempelbutiken Centrum</cbc:Name>" in name_only
