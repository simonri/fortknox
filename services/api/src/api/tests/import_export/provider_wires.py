"""The provider payloads the entity mapper suites import, each beside the provider mapper it goes through.

What each mapper makes of its payload is recorded from Accounted (docs/port/tools/parity/record_import_export_party_mappers.py)
and read back by `provider_dto`; the parity tests of the provider mappers assert the ports against the same recording. Data
only: the recorder loads this file on its own."""

from typing import Any

type Wire = dict[str, Any]


def _bokio_invoice(**over: Any) -> Wire:
  return {
    "id": "8f2c1d3e-0b4a-4c5d-9e6f-7a8b9c0d1e2f",
    "invoiceNumber": "7",
    "status": "paid",
    "invoiceDate": "2025-10-01",
    "dueDate": "2025-10-31",
    "currency": "SEK",
    "totalAmount": 1950,
    "totalTax": 390,
    "paidAmount": 1950,
    "customerRef": {"id": "55c899c5-82b2-47fa-9c51-e35fc9b26443", "name": "customer 1"},
    "lineItems": BOKIO_LINES,
    **over,
  }


def _bokio_line(id_: int, description: str, unit: str, quantity: int, price: int, product_type: str = "services", rate: int = 25) -> Wire:
  return {
    "id": id_,
    "description": description,
    "itemType": "salesItem",
    "productType": product_type,
    "unitType": unit,
    "quantity": quantity,
    "unitPrice": price,
    "taxRate": rate,
  }


BOKIO_LINES: list[Wire] = [
  _bokio_line(11, "Consultancy services", "hour", 10, 100) | {"itemRef": {"id": "835ba700-b306-4bd9-8447-59207b6b0002", "description": "Consultancy"}},
  _bokio_line(12, "Hotel", "unspecified", 2, 200),
  {"id": 13, "description": "Conference: two nights", "itemType": "descriptionOnlyItem"},
  _bokio_line(14, "Cables", "piece", 1, 160, "goods"),
  {"id": 15, "description": "Delivered on site", "itemType": "descriptionOnlyItem"},
]


def _visma_supplier_invoice(rows: list[tuple[int, float, float]], **over: Any) -> Wire:
  """A Visma SupplierInvoiceApi payload: `Rows` are debit/credit accounting rows."""
  payable = next((row for row in rows if str(row[0]).startswith("244")), None)
  return {
    "Id": "v-1",
    "InvoiceNumber": "5530",
    "InvoiceDate": "2026-06-01",
    "DueDate": "2026-06-30",
    "CurrencyCode": "SEK",
    "TotalAmount": payable[2] - payable[1] if payable else 0,
    "PaymentStatus": 3,
    "SupplierName": "Leverantör AB",
    "Rows": [{"LineNumber": i + 1, "AccountNumber": account, "DebetAmount": debit, "CreditAmount": credit} for i, (account, debit, credit) in enumerate(rows)],
    **over,
  }


def _fortnox_supplier_invoice(rows: list[tuple[int | None, float]], **over: Any) -> Wire:
  """A Fortnox SupplierInvoice payload: `SupplierInvoiceRows` carry a signed Total."""
  return {
    "GivenNumber": "311",
    "SupplierName": "Leverantör AB",
    "InvoiceDate": "2026-06-01",
    "DueDate": "2026-06-30",
    "Currency": "SEK",
    "Booked": True,
    "Cancelled": False,
    "Balance": 1250,
    "Total": 1250,
    "SupplierInvoiceRows": [{**({"Account": account} if account else {}), "Total": total} for account, total in rows],
    **over,
  }


def _fortnox_credit(**over: Any) -> Wire:
  """InvoiceFull as Fortnox serialises a credit note: `Credit` is the string "true", amounts are negative, the row
  carries the sign on the quantity and the balance is settled against the debit invoice."""
  return {
    "DocumentNumber": "1043",
    "CustomerNumber": "12",
    "CustomerName": "Kund AB",
    "InvoiceDate": "2026-03-10",
    "DueDate": "2026-04-09",
    "Currency": "SEK",
    "Credit": "true",
    "CreditInvoiceReference": "1038",
    "Booked": True,
    "Sent": True,
    "Cancelled": False,
    "VATIncluded": False,
    "Net": -1000,
    "TotalVAT": -250,
    "Total": -1250,
    "Balance": 0,
    "InvoiceRows": [_CREDIT_ROW],
    **over,
  }


def _row(id_: int, description: str, quantity: str, price: float, total: float, vat: int) -> Wire:
  return {"RowId": id_, "Description": description, "DeliveredQuantity": quantity, "Price": price, "Total": total, "VAT": vat}


_CREDIT_ROW = _row(1, "Konsulttimmar", "-2.00", 500, -1000, 25) | {"Unit": "tim"}


def _settlement_row(id_: int, account: int, description: str, vat: int, amount: float) -> Wire:
  amounts = {"PriceExcludingVAT": amount, "TotalExcludingVAT": amount}
  return _row(id_, description, "1.00", amount, amount, vat) | {"AccountNumber": account, "Unit": "st"} | amounts


_FORTNOX_LIST = {
  "DocumentNumber": 4,
  "InvoiceDate": "2025-11-01",
  "DueDate": "2025-12-01",
  "CustomerName": "Ronaldiniho",
  "Currency": "SEK",
  "Total": 1845000,
  "Balance": 1845000,
  "Sent": True,
}
_ORG = "556055-1234"
_BOKIO_CUSTOMER_ID = "55c899c5-82b2-47fa-9c51-e35fc9b26443"
_REVERSE_CHARGE_ROWS: list[tuple[int, float, float]] = [(5420, 1840, 0), (2645, 460, 0), (2614, 0, 460), (2440, 0, 1840)]
_EUR_SUPPLIER = {"IBAN": "DE89370400440532013000", "BIC": "COBADEFFXXX"}
_BL_PAID = {"entityId": 1, "invoiceNumber": 1, "invoiceDate": "2026-01-01", "amountInLocalCurrency": 1000, "vatAmount": 200}
_BRIOX_PART_PAID = {"id": 1, "invoice_date": "2026-01-01", "total_amount": 1250, "vat_amount": 250, "balance": 250}
_BOKIO_PAID = {"id": "a", "invoiceNumber": 5, "invoiceDate": "2026-01-01", "totalAmount": 1000, "totalTax": 200, "status": "paid"}

WIRES: dict[str, tuple[str, Wire]] = {
  # entity-mapper-bokio-rows
  "bokio_invoice": ("bokio.salesInvoice", _bokio_invoice()),
  "bokio_moved_line": ("bokio.salesInvoice", _bokio_invoice(lineItems=[{**BOKIO_LINES[0], "id": 504}, *BOKIO_LINES[1:]])),
  "bokio_descending": ("bokio.salesInvoice", _bokio_invoice(lineItems=BOKIO_LINES[::-1])),
  "bokio_free_line": (
    "bokio.salesInvoice",
    # A free line on a 0 % rate: a product row that carries no money must still not make the invoice read as mixed-rate.
    _bokio_invoice(totalAmount=1250, totalTax=250, lineItems=[BOKIO_LINES[0], _bokio_line(16, "Free setup", "piece", 0, 0, rate=0)]),
  ),
  "bokio_draft": ("bokio.salesInvoice", _bokio_invoice(invoiceNumber=None, status="draft", paidAmount=0)),
  "bokio_cancelled": ("bokio.salesInvoice", _bokio_invoice(invoiceNumber=None, status="cancelled", paidAmount=0)),
  # entity-mapper-counter-rows
  "visma_payable": ("visma.supplierInvoice", _visma_supplier_invoice([(6530, 1000, 0), (2641, 250, 0), (2440, 0, 1250)])),
  "fortnox_payable": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(2440, -1250), (2640, 250), (6540, 1000)])),
  # 5 000 kr premium, SLP 24.26 % booked 7533 D / 2514 K by the source.
  "visma_pension": ("visma.supplierInvoice", _visma_supplier_invoice([(7410, 5000, 0), (7533, 1213, 0), (2514, 0, 1213), (2440, 0, 5000)])),
  "fortnox_reverse_charge": (
    "fortnox.supplierInvoice",
    _fortnox_supplier_invoice([(2440, -1840), (5420, 1840), (2645, 460), (2614, -460)], Total=1840, Balance=1840),
  ),
  "visma_ore_rounding": (
    "visma.supplierInvoice",
    _visma_supplier_invoice([(4000, 719.52, 0), (2641, 179.88, 0), (3740, 0, 0.40), (2440, 0, 899)]),
  ),
  "fortnox_missing_cost": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(2440, -1250), (2641, 250)])),
  "fortnox_only_payable": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(2440, -1250)])),
  "visma_zero_vat": ("visma.supplierInvoice", _visma_supplier_invoice(_REVERSE_CHARGE_ROWS, TotalVatAmount=0)),
  "fortnox_net_priced": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(5410, 1000)])),
  "visma_stated_vat": (
    "visma.supplierInvoice",
    _visma_supplier_invoice([(6530, 1000, 0), (2641, 250, 0), (2440, 0, 1250)], TotalVatAmount=250),
  ),
  "fortnox_ordinary": (
    "fortnox.supplierInvoice",
    _fortnox_supplier_invoice(
      [], SupplierInvoiceRows=[{"Account": 5410, "Total": 1000, "VAT": 25, "Price": 500, "Quantity": 2, "Description": "Kontorsstolar"}]
    ),
  ),
  "visma_credit_rows": (
    "visma.supplierInvoice",
    _visma_supplier_invoice([(2440, 1250, 0), (4010, 0, 1000), (2641, 0, 250)], IsCreditInvoice=True, PaymentStatus=6),
  ),
  # entity-mapper-row-accounts
  "bokio_unaccounted": (
    "bokio.enrichedSupplierInvoice",
    {
      "id": "bokio-1",
      "invoiceNumber": "1001",
      "invoiceDate": "2026-01-02",
      "dueDate": "2026-02-01",
      "currency": "SEK",
      "totalAmount": 1250,
      "remainingAmount": 1250,
      "supplierRef": {"id": "party-1", "name": "Leverantör AB"},
      "lineItems": [{"description": "Konsulttimmar", "quantity": 10, "unitPrice": 100, "taxRate": 25}],
    },
  ),
  "fortnox_one_unaccounted": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(6540, 800), (None, 200), (2640, 250), (2440, -1250)])),
  "fortnox_accounted": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(6540, 1000), (2640, 250), (2440, -1250)])),
  "fortnox_unaccounted_mismatch": ("fortnox.supplierInvoice", _fortnox_supplier_invoice([(None, 200), (2440, -1250)])),
  # entity-mapper-visma-currency
  "visma_eur": (
    "visma.salesInvoice",
    {
      "Id": "eur-1",
      "InvoiceNumber": 2001,
      "InvoiceDate": "2026-03-10",
      "CurrencyCode": "EUR",
      "CurrencyRate": 11.2,
      "TotalAmount": 112000,
      "TotalVatAmount": 22400,
      "TotalAmountInvoiceCurrency": 10000,
      "TotalVatAmountInvoiceCurrency": 2000,
      "RemainingAmount": 0,
      "RemainingAmountInvoiceCurrency": 0,
      "PaymentStatus": 0,
      "InvoiceCustomerName": "Kund AB",
      "Rows": [{"LineNumber": 1, "Text": "Konsulttjänst", "Quantity": 1, "UnitPrice": 8000, "AmountNoVat": 8000, "PercentVat": 25}],
    },
  ),
  # entity-mapper-vat
  "fortnox_list": ("fortnox.salesInvoice", _FORTNOX_LIST),
  "fortnox_detail": (
    "fortnox.salesInvoice",
    {
      **_FORTNOX_LIST,
      "Net": 1476000,
      "TotalVAT": 369000,
      "InvoiceRows": [{"RowId": 1, "Description": "Konsultarvode", "DeliveredQuantity": 1, "Price": 1476000, "Total": 1476000, "VAT": 25}],
    },
  ),
  # entity-mapper-status
  "fortnox_draft": (
    "fortnox.salesInvoice",
    {
      "DocumentNumber": "4711",
      "InvoiceDate": "2026-10-20",
      "DueDate": "2026-11-19",
      "Currency": "SEK",
      "CustomerName": "Kund AB",
      "Sent": False,
      "Booked": False,
      "Cancelled": False,
      "Total": 1250,
      "Net": 1000,
      "TotalVAT": 250,
      "Balance": 0,
      "VATIncluded": False,
      "InvoiceRows": [
        _row(1, "Konsulttimmar", "8", 100, 800, 25) | {"AccountNumber": 3041},
        _row(2, "Resa", "1", 200, 200, 25) | {"AccountNumber": 3041},
      ],
    },
  ),
  # entity-mapper-credit-notes
  "fortnox_credit": ("fortnox.salesInvoice", _fortnox_credit()),
  "fortnox_credit_list": (
    "fortnox.salesInvoice",
    {k: v for k, v in _fortnox_credit().items() if k not in ("Credit", "CreditInvoiceReference", "InvoiceRows", "Net", "TotalVAT")},
  ),
  "fortnox_credited_original": (
    "fortnox.salesInvoice",
    _fortnox_credit(
      DocumentNumber="1038",
      Credit="false",
      CreditInvoiceReference="1043",
      Net=1000,
      TotalVAT=250,
      Total=1250,
      InvoiceRows=[_CREDIT_ROW | {"DeliveredQuantity": "2.00", "Total": 1000}],
    ),
  ),
  "briox_credit": (
    "briox.salesInvoice",
    {
      "id": 71,
      "invoice_number": "2044",
      "invoice_date": "2026-03-10",
      "due_date": "2026-04-09",
      "total_amount": "-1250.00",
      "net_amount": "-1000.00",
      "vat_amount": "-250.00",
      "balance": "0.00",
      "customer_name": "Kund AB",
      "booked": True,
      "rows": [{"id": 1, "description": "Konsulttimmar", "quantity": "-2", "price": "500.00", "total": "-1000.00", "vat_rate": "25"}],
    },
  ),
  "fortnox_mixed_signs": (
    "fortnox.salesInvoice",
    _fortnox_credit(
      Net=-900,
      TotalVAT=-225,
      Total=-1125,
      InvoiceRows=[_row(1, "Retur vara", "-2.00", 500, -1000, 25), _row(2, "Returavgift", "1.00", 100, 100, 25)],
    ),
  ),
  "fortnox_settlement": (
    "fortnox.salesInvoice",
    {
      "DocumentNumber": "2207",
      "CustomerNumber": "31",
      "CustomerName": "Kund AB",
      "InvoiceDate": "2026-02-28",
      "DueDate": "2026-03-30",
      "Currency": "SEK",
      "InvoiceType": "AGREEMENTINVOICE",
      "ContractReference": 14,
      "Credit": "false",
      "CreditInvoiceReference": 0,
      "Booked": True,
      "Sent": True,
      "Cancelled": False,
      "VATIncluded": False,
      "Net": -632.21,
      "TotalVAT": 39.15,
      "Gross": -593.06,
      "RoundOff": 0.06,
      "Total": -593,
      "Balance": -593,
      "InvoiceRows": [
        _settlement_row(1, 3003, "Kreditering", 6, -1037.9),
        _settlement_row(2, 3001, "Serviceavgift", 25, 155.69),
        _settlement_row(3, 3001, "Månadsavgift", 25, 250),
      ],
    },
  ),
  "fortnox_zero_total": (
    "fortnox.salesInvoice",
    _fortnox_credit(Net=250, TotalVAT=-250, Total=0, InvoiceRows=[_row(1, "Retur vara", "-2.00", 500, -1000, 25), _row(2, "Avgift", "1.00", 1250, 1250, 0)]),
  ),
  "credit_fortnox": (
    "fortnox.supplierInvoice",
    {
      "GivenNumber": "312",
      "SupplierName": "Leverantör AB",
      "InvoiceDate": "2026-03-10",
      "DueDate": "2026-04-09",
      "Currency": "SEK",
      "Credit": True,
      "CreditReference": 311,
      "Booked": True,
      "Total": -1250,
      "VAT": -250,
      "Balance": 0,
      "SupplierInvoiceRows": [{"Account": 2440, "Total": 1250}, {"Account": 4010, "Total": -1000}, {"Account": 2641, "Total": -250}],
    },
  ),
  "credit_visma": (
    "visma.supplierInvoice",
    {
      "Id": "v",
      "InvoiceNumber": "K-1",
      "InvoiceDate": "2026-03-10",
      "CurrencyCode": "SEK",
      "IsCreditInvoice": True,
      "TotalAmount": -1250,
      "VatAmount": -250,
      "PaymentStatus": 6,
      "Status": 1,
      "SupplierName": "Leverantör AB",
      "Rows": [],
    },
  ),
  "credit_bokio": (
    "bokio.supplierInvoice",
    {
      "id": "b",
      "invoiceNumber": "K-1",
      "invoiceDate": "2026-03-10",
      "currency": "SEK",
      "totalAmount": -1250,
      "totalTax": -250,
      "remainingAmount": 0,
      "supplierRef": {"id": "s", "name": "Leverantör AB"},
      "lineItems": [],
    },
  ),
  "credit_briox": (
    "briox.supplierInvoice",
    {
      "id": 81,
      "invoice_number": "K-1",
      "invoice_date": "2026-03-10",
      "total_amount": "-1250.00",
      "net_amount": "-1000.00",
      "vat_amount": "-250.00",
      "balance": "0.00",
      "supplier_name": "Leverantör AB",
      "booked": True,
    },
  ),
  "credit_bjornlunden": (
    "bjornlunden.supplierInvoice",
    {
      "entityId": 912,
      "invoiceNumber": "K-1",
      "invoiceDate": "2026-03-10",
      "currency": "SEK",
      "supplierName": "Leverantör AB",
      "amountInLocalCurrency": -1250,
      "amountPaidInLocalCurrency": -1250,
      "paid": True,
      "status": [2],
    },
  ),
  # entity-mapper-country-type: customers
  "se_customer_fortnox": (
    "fortnox.customer",
    {"CustomerNumber": "1", "Name": "Kund AB", "Type": "COMPANY", "OrganisationNumber": _ORG, "Country": "Sverige"},
  ),
  "se_customer_fortnox_no_org": ("fortnox.customer", {"CustomerNumber": "2", "Name": "Kund", "Type": "COMPANY", "Country": "Sverige"}),
  "se_customer_briox": ("briox.customer", {"id": 1, "name": "Kund AB", "type": "company", "org_number": _ORG, "country": "Sweden"}),
  "se_customer_bjornlunden": ("bjornlunden.customer", {"id": "1", "name": "Kund AB", "organisationNumber": _ORG, "country": "Sverige"}),
  "se_customer_bokio_code": ("bokio.customer", {"id": "c1", "name": "Kund AB", "type": "company", "orgNumber": _ORG, "address": {"country": "SE"}}),
  "se_customer_bokio_name": ("bokio.customer", {"id": "c2", "name": "Kund AB", "type": "company", "address": {"country": "Sverige"}}),
  # CustomerApi names it InvoiceCountryCode; SupplierApi names it CountryCode.
  "se_customer_visma": (
    "visma.customer",
    {"Id": "v1", "CustomerNumber": "1", "Name": "Kund AB", "CorporateIdentityNumber": _ORG, "InvoiceCountryCode": "SE"},
  ),
  "se_customer_wint": (
    "wint.customer",
    {"Id": 1, "Name": "Kund AB", "Type": "Company", "OrgNumber": _ORG, "BillingAddress": {"CountryCode": "SE"}},
  ),
  "de_customer_fortnox": ("fortnox.customer", {"CustomerNumber": "3", "Name": "Kunde GmbH", "Type": "COMPANY", "Country": "Tyskland"}),
  "de_customer_visma": ("visma.customer", {"Id": "v2", "CustomerNumber": "2", "Name": "Kunde", "InvoiceCountryCode": "DE"}),
  "customer_empty_country": ("bokio.customer", {"id": "c3", "name": "Kund AB", "type": "company", "orgNumber": _ORG, "address": {"country": ""}}),
  "fortnox_invoice_customer": (
    "fortnox.salesInvoice",
    {"DocumentNumber": "1001", "CustomerName": "Kund AB", "Country": "Sverige", "InvoiceDate": "2026-09-01", "Currency": "SEK", "Total": 1250},
  ),
  # entity-mapper-country-type: suppliers
  "se_supplier_fortnox": (
    "fortnox.supplier",
    {"SupplierNumber": "1", "Name": "Leverantör AB", "OrganisationNumber": _ORG, "Country": "Sverige"},
  ),
  "se_supplier_briox": ("briox.supplier", {"id": 1, "name": "Leverantör AB", "country": "Sweden"}),
  "se_supplier_bjornlunden": ("bjornlunden.supplier", {"id": "1", "name": "Leverantör AB", "organisationId": _ORG, "countryCode": "SE"}),
  "se_supplier_bokio": ("bokio.supplier", {"id": "s1", "name": "Leverantör AB", "address": {"country": "Sverige"}}),
  "se_supplier_visma": ("visma.supplier", {"Id": "v1", "SupplierNumber": "1", "Name": "Leverantör AB", "CountryCode": "SE"}),
  "no_supplier_fortnox": ("fortnox.supplier", {"SupplierNumber": "2", "Name": "Leverandør AS", "Country": "Norge"}),
  "de_supplier_fortnox": (
    "fortnox.supplier",
    {"SupplierNumber": "7", "Name": "Lieferant", "Country": "Bundesrepublik Deutschland", "CountryCode": "DE"},
  ),
  # entity-mapper-customer-number
  "number_fortnox": ("fortnox.customer", {"CustomerNumber": "1001", "Name": "Kund AB"}),
  "number_visma": ("visma.customer", {"Id": "6f1c9a52-0000-4000-8000-000000000001", "CustomerNumber": "27", "Name": "Kund AB"}),
  "number_briox": ("briox.customer", {"id": 88, "customer_number": "K-12", "name": "Kund AB"}),
  "no_number_briox": ("briox.customer", {"id": 88, "name": "Kund AB"}),
  "number_bokio": ("bokio.customer", {"id": _BOKIO_CUSTOMER_ID, "customerNumber": "17", "name": "Kund AB"}),
  "no_number_bokio": ("bokio.customer", {"id": _BOKIO_CUSTOMER_ID, "name": "Kund AB"}),
  "number_bjornlunden": ("bjornlunden.customer", {"entityId": 1, "id": 1001, "name": "Kund AB"}),
  "number_wint": ("wint.customer", {"Id": 42, "Name": "Kund AB"}),
  # entity-mapper-supplier-bank and entity-mapper-supplier-default-account
  "bank_fortnox": (
    "fortnox.supplier",
    {"SupplierNumber": "7", "Name": "Lieferant GmbH", "ClearingNumber": "8327-9", "BankAccountNumber": "1234567", **_EUR_SUPPLIER, "Currency": "EUR"},
  ),
  "bank_visma": (
    "visma.supplier",
    {
      "Id": "s-1",
      "Name": "Lieferant GmbH",
      "Clearing": "8327-9",
      "BankAccountNumber": "1234567",
      "BankIban": _EUR_SUPPLIER["IBAN"],
      "BankBic": _EUR_SUPPLIER["BIC"],
      "CurrencyCode": "EUR",
    },
  ),
  "bank_bokio_transfer": (
    "bokio.supplier",
    {
      "id": "s-1",
      "name": "Lieferant GmbH",
      "currency": "EUR",
      "paymentDetails": {"type": "transfer", "clearingNumber": "8327-9", "accountNumber": "1234567"},
    },
  ),
  "bank_bokio_international": (
    "bokio.supplier",
    {
      "id": "s-1",
      "name": "Lieferant GmbH",
      "currency": "EUR",
      "paymentDetails": {"type": "internationalPayment", "iban": _EUR_SUPPLIER["IBAN"], "bic": _EUR_SUPPLIER["BIC"]},
    },
  ),
  "predefined_account": ("fortnox.supplier", {"SupplierNumber": "7", "Name": "Leverantör AB", "PreDefinedAccount": "5410"}),
  "predefined_account_empty": ("fortnox.supplier", {"SupplierNumber": "7", "Name": "Leverantör AB", "PreDefinedAccount": ""}),
  # invoice-settlement-doors
  "doors_bokio_draft": ("bokio.salesInvoice", {k: v for k, v in _BOKIO_PAID.items() if k != "invoiceNumber"} | {"paidAmount": 1000, "status": "draft"}),
  "doors_bokio_unknown_status": ("bokio.salesInvoice", {**_BOKIO_PAID, "totalAmount": 1250, "totalTax": 250, "paidAmount": 1250, "status": "somethingNew"}),
  "doors_bokio_paid": ("bokio.salesInvoice", _BOKIO_PAID),
  "doors_fortnox_fallback_draft": (
    "fortnox.supplierInvoice",
    {"GivenNumber": 7, "InvoiceDate": "2026-01-01", "Total": 1250, "TotalVAT": 250, "Balance": 250, "Booked": False},
  ),
  "doors_briox_supplier": ("briox.supplierInvoice", _BRIOX_PART_PAID),
  "doors_briox_sales": ("briox.salesInvoice", _BRIOX_PART_PAID),
  "doors_bl_sales_status": ("bjornlunden.salesInvoice", {**_BL_PAID, "status": [2]}),
  "doors_bl_supplier_status": ("bjornlunden.supplierInvoice", {**_BL_PAID, "status": [2]}),
  "doors_bl_sales_flag": ("bjornlunden.salesInvoice", {**_BL_PAID, "paid": True}),
  "doors_bl_supplier_flag": ("bjornlunden.supplierInvoice", {**_BL_PAID, "paid": True}),
  # migration-job-review
  "review_bokio_numberless": (
    "bokio.supplierInvoice",
    {
      "id": "si-1",
      "invoiceDate": "2026-02-10",
      "currency": "SEK",
      "totalAmount": 450,
      "remainingAmount": 0,
      "supplierRef": {"id": "supplier", "name": "Leverantören AB"},
      "lineItems": [],
    },
  ),
  "review_visma_eur_without_total": (
    "visma.salesInvoice",
    {
      "Id": "eur-1",
      "InvoiceNumber": 2001,
      "InvoiceDate": "2026-03-10",
      "CurrencyCode": "EUR",
      "TotalAmount": 112000,
      "TotalVatAmount": 22400,
      "RemainingAmount": 0,
      "PaymentStatus": 0,
      "InvoiceCustomerName": "Kund AB",
    },
  ),
}
