"""Ports of src/lib/invoices/__tests__/peppol-identifiers.test.ts (5) and peppol-inbound-ubl.test.ts (7): the Peppol
participant identifier rules and the inbound UBL-JSON reader (invoicing.api.09)."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from api.invoices.peppol_identifiers import is_peppol_scheme, normalize_peppol_identifier
from api.invoices.peppol_inbound_ubl import (
  PeppolInboundAttachment,
  PeppolInboundEndpoint,
  PeppolInboundLine,
  PeppolInboundTaxSubtotal,
  PeppolInboundTotals,
  parse_ubl_json_document,
  swedish_org_number_from,
  ubl_attr,
  ubl_children,
  ubl_text,
)

# Qvalia's live UBL-JSON for the first inbound sandbox invoice (contact data sanitized).
QVALIA_MESSAGE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "qvalia-inbound-invoice.json").read_text("utf-8"))


# ── peppol-identifiers.ts ──


class TestNormalizePeppolIdentifier:
  def test_reduces_a_swedish_organisation_number_0007_to_its_ten_digits(self) -> None:
    assert normalize_peppol_identifier("0007", "5595386219") == "5595386219"
    assert normalize_peppol_identifier("0007", "559538-6219") == "5595386219"
    assert normalize_peppol_identifier("0007", " 559538 6219 ") == "5595386219"
    assert normalize_peppol_identifier("0007", "165595386219") == "5595386219"
    assert normalize_peppol_identifier("0007", "16 559538-6219") == "5595386219"

  def test_does_not_strip_a_leading_16_unless_twelve_digits_remain(self) -> None:
    assert normalize_peppol_identifier("0007", "1655953862") == "1655953862"
    assert normalize_peppol_identifier("0007", "1655953862190") == "1655953862190"

  def test_only_removes_whitespace_for_other_schemes(self) -> None:
    assert normalize_peppol_identifier("0088", "73 0000 0000 1") == "73000000001"
    assert normalize_peppol_identifier("0192", "987 654 321") == "987654321"
    assert normalize_peppol_identifier("9915", "b-AT-1234 ") == "b-AT-1234"

  def test_returns_an_empty_string_when_nothing_identifying_is_left(self) -> None:
    assert normalize_peppol_identifier("0007", "--") == ""
    assert normalize_peppol_identifier("0088", "   ") == ""


class TestIsPeppolScheme:
  def test_accepts_four_digit_icd_codes_only_whitespace_tolerated(self) -> None:
    assert is_peppol_scheme("0007") is True
    assert is_peppol_scheme(" 0088 ") is True
    assert is_peppol_scheme("SE:ORGNR") is False
    assert is_peppol_scheme("07") is False
    assert is_peppol_scheme("") is False


# ── peppol-inbound-ubl.ts ──


class TestParseUblJsonDocument:
  def test_reads_the_qvalia_inbound_invoice_end_to_end(self) -> None:
    doc = parse_ubl_json_document(QVALIA_MESSAGE)
    assert doc is not None

    assert doc.document_type == "Invoice"
    assert doc.document_id == "20267497"
    assert doc.customization_id == "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
    assert doc.issue_date == "2026-08-21"
    assert doc.due_date == "2026-09-20"
    assert doc.type_code == "380"
    assert doc.currency == "SEK"
    assert doc.buyer_reference == "Test kundreferens"

    supplier = doc.supplier
    assert (supplier.name, supplier.endpoint, supplier.legal_company_id, supplier.org_number, supplier.vat_number) == (
      "Qvalia AB",
      PeppolInboundEndpoint("0007", "5567321707"),
      "5567321707",
      "5567321707",
      "SE556732170701",
    )
    assert (supplier.street, supplier.city, supplier.postal_zone, supplier.country_code, supplier.email) == (
      "Wallingatan 33 3tr",
      "Stockholm",
      "11124",
      "SE",
      "help@qvalia.com",
    )
    customer = doc.customer
    assert (customer.name, customer.endpoint, customer.org_number) == ("Arcim Technology AB", PeppolInboundEndpoint("0007", "5595386219"), "5595386219")

    assert len(doc.payment_means) == 1
    means = doc.payment_means[0]
    assert (means.code, means.account_id, means.branch_id, means.bankgiro, means.plusgiro, means.iban) == ("30", "12344321", "BBAN", None, None, None)

    assert doc.totals == PeppolInboundTotals(
      line_extension=Decimal(100),
      tax_exclusive=Decimal(100),
      tax_inclusive=Decimal(112),
      allowance_total=None,
      charge_total=Decimal(0),
      prepaid=None,
      payable_rounding=Decimal(0),
      payable=Decimal(112),
      tax_amount=Decimal(12),
    )
    assert doc.tax_subtotals == [PeppolInboundTaxSubtotal(Decimal(100), Decimal(12), "S", Decimal(12), None)]
    assert doc.lines == [
      PeppolInboundLine(
        id="1",
        name="New test item",
        description=None,
        quantity=Decimal(1),
        unit_code="EA",
        price_amount=Decimal(100),
        line_extension_amount=Decimal(100),
        vat_category_id="S",
        vat_percent=Decimal(12),
        sellers_item_id="123789",
        buyer_accounting_cost=None,
      )
    ]
    assert doc.attachments == []
    assert doc.warnings == []

  def test_reads_the_oasis_ubl_json_shape_bare_keys_attributes_beside_the_text_and_swedish_giro_branches(self) -> None:
    doc = parse_ubl_json_document(
      {
        "Invoice": {
          "ID": [{"_": "F-1"}],
          "IssueDate": [{"_": "2026-08-01"}],
          "DocumentCurrencyCode": [{"_": "SEK"}],
          "AccountingSupplierParty": [
            {
              "Party": [
                {
                  "EndpointID": [{"_": "5560160680", "schemeID": "0007"}],
                  "PartyLegalEntity": [{"RegistrationName": [{"_": "Säljare AB"}], "CompanyID": [{"_": "556016-0680"}]}],
                }
              ]
            }
          ],
          "AccountingCustomerParty": [{"Party": [{"EndpointID": [{"_": "5595386219", "schemeID": "0007"}]}]}],
          "PaymentMeans": [
            {
              "PaymentMeansCode": [{"_": "30"}],
              "PaymentID": [{"_": "123456789"}],
              "PayeeFinancialAccount": [{"ID": [{"_": "991-2346"}], "FinancialInstitutionBranch": [{"ID": [{"_": "SE:BANKGIRO"}]}]}],
            },
            {"PaymentMeansCode": [{"_": "58"}], "PayeeFinancialAccount": [{"ID": [{"_": "SE45 5000 0000 0583 9825 7466"}]}]},
          ],
          "LegalMonetaryTotal": [{"PayableAmount": [{"_": "125.50", "currencyID": "SEK"}]}],
          "InvoiceLine": [
            {
              "ID": [{"_": "1"}],
              "InvoicedQuantity": [{"_": "2", "unitCode": "HUR"}],
              "LineExtensionAmount": [{"_": "100"}],
              "Item": [{"Name": [{"_": "Rådgivning"}]}],
            }
          ],
        },
      }
    )
    assert doc is not None
    assert doc.supplier.org_number == "5560160680"
    assert (doc.payment_means[0].payment_id, doc.payment_means[0].bankgiro, doc.payment_means[0].branch_id) == ("123456789", "9912346", "SE:BANKGIRO")
    assert doc.payment_means[1].iban == "SE4550000000058398257466"
    assert doc.totals.payable == Decimal("125.5")
    assert (doc.lines[0].quantity, doc.lines[0].unit_code, doc.lines[0].name) == (Decimal(2), "HUR", "Rådgivning")
    assert doc.warnings == []

  def test_recognizes_credit_notes_billing_references_and_embedded_attachments(self) -> None:
    doc = parse_ubl_json_document(
      {
        "CreditNote": {
          "cbc:ID": [{"_": "K-9"}],
          "cac:BillingReference": [{"cac:InvoiceDocumentReference": [{"cbc:ID": [{"_": "F-1"}]}]}],
          "cac:AdditionalDocumentReference": [
            {
              "cbc:ID": [{"_": "spec"}],
              "cac:Attachment": [{"cbc:EmbeddedDocumentBinaryObject": [{"_": "UjBsR09E", "$": {"mimeCode": "application/pdf", "filename": "spec.pdf"}}]}],
            }
          ],
          "cac:AccountingSupplierParty": [{"cac:Party": [{"cbc:EndpointID": [{"_": "1", "$": {"schemeID": "0088"}}]}]}],
          "cac:AccountingCustomerParty": [{"cac:Party": [{}]}],
          "cac:LegalMonetaryTotal": [{"cbc:PayableAmount": [{"_": "-100"}]}],
          "cac:CreditNoteLine": [{"cbc:ID": [{"_": "1"}], "cbc:CreditedQuantity": [{"_": "1"}]}],
        },
      }
    )
    assert doc is not None
    assert doc.document_type == "CreditNote"
    assert doc.billing_references == ["F-1"]
    assert doc.attachments == [
      PeppolInboundAttachment(id="spec", description=None, filename="spec.pdf", mime_type="application/pdf", base64="UjBsR09E", external_uri=None)
    ]
    assert doc.supplier.org_number is None
    assert doc.totals.payable == Decimal(-100)

  def test_returns_none_for_non_ubl_input_and_records_warnings_instead_of_raising_on_thin_documents(self) -> None:
    assert parse_ubl_json_document(None) is None
    assert parse_ubl_json_document({"Order": {}}) is None
    thin = parse_ubl_json_document({"Invoice": {"cac:InvoiceLine": [], "cbc:ID": [{"_": "X"}]}})
    assert thin is not None
    assert thin.document_id == "X"
    assert {"no lines", "payable amount missing"} <= set(thin.warnings)


class TestUblHelpers:
  def test_read_prefixed_and_bare_keys_attributes_in_both_placements_and_org_numbers(self) -> None:
    node = {"cbc:ID": [{"_": "a", "$": {"schemeID": "x"}}], "Name": "plain"}
    assert ubl_text(node, "ID") == "a"
    assert ubl_attr(ubl_children(node, "ID")[0], "schemeID") == "x"
    assert ubl_text(node, "Name") == "plain"
    assert swedish_org_number_from("556016-0680") == "5560160680"
    assert swedish_org_number_from("165560160680") == "5560160680"
    assert swedish_org_number_from("12", None) is None
    assert swedish_org_number_from("198003740118") == "8003740118"
    assert swedish_org_number_from("BE5560160680", "5560160680") == "5560160680"


def _with_party(container: str, endpoint: str, scheme: str) -> Any:
  return parse_ubl_json_document(
    {
      "Invoice": [
        {
          "cbc:ID": [{"_": "1"}],
          container: [{"cac:Party": [{"cbc:EndpointID": [{"_": endpoint, "$": {"schemeID": scheme}}]}]}],
          "cac:InvoiceLine": [],
        }
      ],
    }
  )


class TestEndpointIdentifiers:
  def test_normalises_the_endpoint_id_the_way_the_recipient_resolver_does(self) -> None:
    def invoice(endpoint: str, scheme: str) -> PeppolInboundEndpoint | None:
      return _with_party("cac:AccountingCustomerParty", endpoint, scheme).customer.endpoint

    assert invoice("16 559538-6219", "0007") == PeppolInboundEndpoint("0007", "5595386219")
    assert invoice("559538-6219", "0007") == PeppolInboundEndpoint("0007", "5595386219")
    assert invoice("73 0000 0000 1", "0088") == PeppolInboundEndpoint("0088", "73000000001")
    assert invoice("--", "0007") is None

  def test_treats_an_endpoint_whose_scheme_is_not_a_four_digit_icd_as_absent_so_it_cannot_fail_the_archive_check(self) -> None:
    def invoice(endpoint: str, scheme: str) -> PeppolInboundEndpoint | None:
      return _with_party("cac:AccountingSupplierParty", endpoint, scheme).supplier.endpoint

    assert invoice("5567321707", "SE:ORGNR") is None
    assert invoice("5567321707", "07") is None
    assert invoice("5567321707", " 0007 ") == PeppolInboundEndpoint("0007", "5567321707")
