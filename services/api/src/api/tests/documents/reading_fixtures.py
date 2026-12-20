"""Port of src/lib/documents/reading/__tests__/fixtures.ts: synthetic documents for the reading tests.

A Peppol invoice and credit note as the Access Point's UBL-JSON (the xml2js rendering of the XML: prefixed keys, every
element an array, text under `_`, attributes under `$`), and inbox extractions of a receipt and a credit note as a
model reads them. Every name and number is made up.
"""

from typing import Any

import pytest
from api.documents.reading.load import PeppolReader
from api.invoices.peppol_inbound_ubl import parse_ubl_json_document
from api.invoices.peppol_inbox_delivery import peppol_document_to_extraction
from api.tests.documents.conftest import fake_while_stubbed
from api.vat import service as vat

# lib/invoices/peppol-reading.ts peppolReader: the invoicing block's parse and mapping, as the callers pass them in.
PEPPOL_READER = PeppolReader(parse=parse_ubl_json_document, to_extraction=peppol_document_to_extraction)

SELLER_ORG = "5500000001"
SELLER_VAT = "SE550000000101"


def fake_seller_country(monkeypatch: pytest.MonkeyPatch) -> None:
  """vat's swedishVatNumberAbroad, while it is a stub: none of these fixtures has an address abroad, so the TS answers
  null for every one of them."""
  fake_while_stubbed(monkeypatch, vat, "swedish_vat_number_abroad", lambda _identity: None)


def _t(value: str | int) -> list[dict[str, Any]]:
  return [{"_": str(value)}]


def _sek(value: int) -> list[dict[str, Any]]:
  return [{"_": str(value), "$": {"currencyID": "SEK"}}]


def _supplier_party() -> list[dict[str, Any]]:
  return [
    {
      "cac:Party": [
        {
          "cbc:EndpointID": [{"_": SELLER_ORG, "$": {"schemeID": "0007"}}],
          "cac:PartyName": [{"cbc:Name": _t("Exempel Leverantör")}],
          "cac:PostalAddress": [
            {
              "cbc:StreetName": _t("Provgatan 1"),
              "cbc:CityName": _t("Exempelstad"),
              "cbc:PostalZone": _t("11122"),
              "cac:Country": [{"cbc:IdentificationCode": _t("SE")}],
            }
          ],
          "cac:PartyTaxScheme": [{"cbc:CompanyID": _t(SELLER_VAT), "cac:TaxScheme": [{"cbc:ID": _t("VAT")}]}],
          "cac:PartyLegalEntity": [{"cbc:RegistrationName": _t("Exempel Leverantör AB"), "cbc:CompanyID": _t(SELLER_ORG)}],
        }
      ]
    }
  ]


def _customer_party() -> list[dict[str, Any]]:
  return [
    {
      "cac:Party": [
        {"cbc:EndpointID": [{"_": "5500000002", "$": {"schemeID": "0007"}}], "cac:PartyLegalEntity": [{"cbc:RegistrationName": _t("Mottagare AB")}]}
      ]
    }
  ]


def _tax_total() -> list[dict[str, Any]]:
  return [
    {
      "cbc:TaxAmount": _sek(250),
      "cac:TaxSubtotal": [
        {
          "cbc:TaxableAmount": _sek(1000),
          "cbc:TaxAmount": _sek(250),
          "cac:TaxCategory": [{"cbc:ID": _t("S"), "cbc:Percent": _t("25"), "cac:TaxScheme": [{"cbc:ID": _t("VAT")}]}],
        }
      ],
    }
  ]


def _monetary_total() -> list[dict[str, Any]]:
  return [{"cbc:LineExtensionAmount": _sek(1000), "cbc:TaxExclusiveAmount": _sek(1000), "cbc:TaxInclusiveAmount": _sek(1250), "cbc:PayableAmount": _sek(1250)}]


def _item() -> list[dict[str, Any]]:
  return [
    {"cbc:Name": _t("Konsulttimme"), "cac:ClassifiedTaxCategory": [{"cbc:ID": _t("S"), "cbc:Percent": _t("25"), "cac:TaxScheme": [{"cbc:ID": _t("VAT")}]}]}
  ]


def peppol_invoice_json() -> dict[str, Any]:
  """A Peppol BIS Billing 3 invoice: 2 hours at 500, 25 % VAT, bankgiro with an OCR reference."""
  return {
    "Invoice": [
      {
        "cbc:CustomizationID": _t("urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"),
        "cbc:ProfileID": _t("urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"),
        "cbc:ID": _t("INV-1001"),
        "cbc:IssueDate": _t("2026-10-01"),
        "cbc:DueDate": _t("2026-10-31"),
        "cbc:InvoiceTypeCode": _t("380"),
        "cbc:DocumentCurrencyCode": _t("SEK"),
        "cbc:BuyerReference": _t("REF-1"),
        "cac:AccountingSupplierParty": _supplier_party(),
        "cac:AccountingCustomerParty": _customer_party(),
        "cac:PaymentMeans": [
          {
            "cbc:PaymentMeansCode": _t("30"),
            "cbc:PaymentID": _t("1234567897"),
            "cac:PayeeFinancialAccount": [{"cbc:ID": _t("1234567"), "cac:FinancialInstitutionBranch": [{"cbc:ID": _t("SE:BANKGIRO")}]}],
          }
        ],
        "cac:TaxTotal": _tax_total(),
        "cac:LegalMonetaryTotal": _monetary_total(),
        "cac:InvoiceLine": [
          {
            "cbc:ID": _t("1"),
            "cbc:InvoicedQuantity": [{"_": "2", "$": {"unitCode": "HUR"}}],
            "cbc:LineExtensionAmount": _sek(1000),
            "cac:Item": _item(),
            "cac:Price": [{"cbc:PriceAmount": _sek(500)}],
          }
        ],
      }
    ]
  }


def peppol_credit_note_json() -> dict[str, Any]:
  """A Peppol credit note crediting INV-1001 in full."""
  return {
    "CreditNote": [
      {
        "cbc:CustomizationID": _t("urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0"),
        "cbc:ID": _t("CN-77"),
        "cbc:IssueDate": _t("2026-10-05"),
        "cbc:CreditNoteTypeCode": _t("381"),
        "cbc:DocumentCurrencyCode": _t("SEK"),
        "cac:BillingReference": [{"cac:InvoiceDocumentReference": [{"cbc:ID": _t("INV-1001")}]}],
        "cac:AccountingSupplierParty": _supplier_party(),
        "cac:AccountingCustomerParty": _customer_party(),
        "cac:TaxTotal": _tax_total(),
        "cac:LegalMonetaryTotal": _monetary_total(),
        "cac:CreditNoteLine": [
          {
            "cbc:ID": _t("1"),
            "cbc:CreditedQuantity": [{"_": "2", "$": {"unitCode": "HUR"}}],
            "cbc:LineExtensionAmount": _sek(1000),
            "cac:Item": _item(),
            "cac:Price": [{"cbc:PriceAmount": _sek(500)}],
          }
        ],
      }
    ]
  }


def receipt_extraction(**overrides: Any) -> dict[str, Any]:
  """A café receipt as the model reads a photo of it: 6 % and 12 % VAT, öresavrundning."""
  return {
    "documentKind": "receipt",
    "legibility": "good",
    "supplier": {
      "name": "Kafé Exempel",
      "orgNumber": "550000-0003",
      "vatNumber": None,
      "address": None,
      "bankgiro": None,
      "plusgiro": None,
      "iban": None,
      "bic": None,
    },
    "invoice": {
      "invoiceNumber": "K-42",
      "invoiceDate": "2026-10-02",
      "dueDate": None,
      "paymentReference": None,
      "currency": "SEK",
      "creditedInvoiceNumber": None,
    },
    "lineItems": [{"description": "Kaffe", "quantity": 1, "unitPrice": 45, "lineTotal": 45, "vatRate": 12, "accountSuggestion": None}],
    "totals": {"subtotal": 134.86, "vatAmount": 13.14, "total": 148, "roundingAmount": 0},
    "vatBreakdown": [
      {"rate": 12, "base": 40.18, "amount": 4.82},
      {"rate": 6, "base": 94.68, "amount": 8.32},
    ],
    "confidence": 1,
    **overrides,
  }


def credit_note_extraction() -> dict[str, Any]:
  """A supplier credit note as the model reads its PDF: amounts below zero, the credited invoice named."""
  return {
    "documentKind": "credit_note",
    "legibility": "good",
    "supplier": {
      "name": "Exempel Leverantör AB",
      "orgNumber": SELLER_ORG,
      "vatNumber": SELLER_VAT,
      "address": None,
      "bankgiro": "123-4567",
      "plusgiro": None,
      "iban": None,
      "bic": None,
    },
    "invoice": {
      "invoiceNumber": "CN-9",
      "invoiceDate": "2026-10-06",
      "dueDate": None,
      "paymentReference": None,
      "currency": "SEK",
      "creditedInvoiceNumber": "INV-0900",
    },
    "lineItems": [{"description": "Återbetalning", "quantity": 1, "unitPrice": -400, "lineTotal": -400, "vatRate": 25, "accountSuggestion": None}],
    "totals": {"subtotal": -400, "vatAmount": -100, "total": -500, "roundingAmount": None},
    "vatBreakdown": [{"rate": 25, "base": -400, "amount": -100}],
    "confidence": 1,
  }
