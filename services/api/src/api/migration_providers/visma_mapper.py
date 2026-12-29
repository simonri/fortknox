"""Visma eAccounting (Spiris) documents as the migration's DTOs (port of src/lib/providers/visma/mapper.ts; the company's
is company_information's).

The header states the VAT total (`TotalVatAmount`) beside a `TotalAmount` that includes VAT, and each row its net
(`AmountNoVat`) and rate (`PercentVat`)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final, NamedTuple

from api.common.js_error import js_str
from api.currency.currency_utils import is_ledger_currency
from api.migration_providers.amounts import line_vat_from_percent, multiply_if_both_present, read_number, resolve_vat_triple
from api.migration_providers.document_state import DocumentState, StatedPayment, document_payment, document_state
from api.migration_providers.provider_dto import (
  Dto,
  Raw,
  amount,
  bas_account_type,
  company_party,
  decimal,
  document_totals,
  non_empty_string,
  nullish,
  pick,
  stated,
  subtract,
  to_number,
)
from api.migration_providers.source_voucher import parse_source_voucher_ref
from api.migration_providers.visma_housework import visma_deduction_kind, visma_household_deduction, visma_household_work
from api.money import round_ore

_CUSTOMER_PAID: Final = 0
_CUSTOMER_OVERDUE: Final = 2
"""CustomerInvoiceApi.PaymentStatus: 0 Paid, 1 Unpaid, 2 Overdue."""

_SUPPLIER_SETTLED: Final = (6, 9)
_SUPPLIER_OVERDUE: Final = (4, 7)
_SUPPLIER_PAYMENT: Final = (4, 5, *_SUPPLIER_SETTLED)
"""SupplierInvoiceApi.PaymentStatus: Unpaid 3, PartiallyPaidOverDue 4, PartiallyPaid 5, Paid 6, OverDue 7, PaidInBank 9. The
others (8, 10 to 17) are bank states where the money has not verifiably left the account, so they stay open payables.
_SUPPLIER_PAYMENT says money moved on the invoice, in full or in part."""

_CUSTOMER_ADDRESS: Final = {
  "streetName": "InvoiceAddress1",
  "additionalStreetName": "InvoiceAddress2",
  "cityName": "InvoiceCity",
  "postalZone": "InvoicePostalCode",
}
_SUPPLIER_ADDRESS: Final = {"streetName": "Address1", "additionalStreetName": "Address2", "cityName": "City", "postalZone": "PostalCode"}
"""A customer (CustomerApi) names its address Invoice*, country included; a supplier (SupplierApi) names it plainly."""


def _stated_number(raw: Raw, key: str) -> Decimal | None:
  """The amount under `key` when it is a JSON number, None for anything else."""
  value = raw.get(key)
  return None if isinstance(value, bool) or not isinstance(value, int | float | Decimal) else decimal(value)


class _Amounts(NamedTuple):
  total: Decimal | None
  vat: Decimal | None
  remaining: Decimal | None


def _remaining(raw: Raw) -> Decimal | None:
  """readRemaining. The /supplierinvoices list omits RemainingAmount: read as 0, every migrated invoice looked settled."""
  return nullish(_stated_number(raw, "RemainingAmount"), _stated_number(raw, "RemainingAmountInvoiceCurrency"))


def _base_amounts(raw: Raw) -> _Amounts:
  return _Amounts(decimal(read_number(raw, ["TotalAmount"])), read_number(raw, ["TotalVatAmount"]), _remaining(raw))


def _sales_amounts(raw: Raw, currency: str) -> _Amounts:
  """salesInvoiceAmounts. CustomerInvoiceApi states TotalAmount, TotalVatAmount and RemainingAmount in the base currency and
  their *InvoiceCurrency twins in the invoice's own, which the rows are priced in. The importer converts at the document's
  rate, so a foreign invoice is read from the twins alone: a missing twin stays unknown rather than borrowing a base figure,
  except a base balance of 0, which is 0 in any currency. Without its own total the invoice has neither net nor VAT, and the
  importer refuses it."""
  if is_ledger_currency(currency.upper()):
    return _base_amounts(raw)
  total = read_number(raw, ["TotalAmountInvoiceCurrency"])
  remaining = _stated_number(raw, "RemainingAmountInvoiceCurrency")
  if remaining is None and _stated_number(raw, "RemainingAmount") == 0:
    remaining = Decimal(0)
  return _Amounts(total, None if total is None else read_number(raw, ["TotalVatAmountInvoiceCurrency"]), remaining)


def _open_balance(status: Any, paid: bool, remaining: Decimal | None, total: Decimal) -> Decimal:
  """openBalance. With a PaymentStatus that says not settled, a zero remaining amount is a payload artefact, not a
  settlement: the balance is the positive amount when one is stated, otherwise the total. Without the enum, or when it says
  settled, the amount keeps its meaning."""
  if status is not None and not paid:
    return remaining if remaining is not None and remaining > 0 else total
  if remaining is not None:
    return remaining
  return Decimal(0) if paid else total


def _sales_status(raw: Raw, paid: bool) -> str:
  """deriveInvoiceStatus. Never a draft: /customerinvoices lists issued invoices only (drafts live under
  /customerinvoicedrafts), and an issued invoice read as a draft is booked again when it is sent."""
  if paid:
    return "paid"
  if raw.get("PaymentStatus") == _CUSTOMER_OVERDUE:
    return "overdue"
  return "booked" if raw.get("IsBooked") is True else "sent"


def _party(name: Any, org_number: Any = None, record: Raw | None = None, address: Mapping[str, str] | None = None, country: str = "") -> Dto:
  """A customer or supplier record as a party; an invoice names only the party's name."""
  party = company_party(name, org_number)
  if record is None or address is None:
    return {**party, "contact": {}}
  return {
    **party,
    "postalAddress": {**pick(record, address), **stated(countryCode=non_empty_string(record.get(country)))},
    "contact": {
      **pick(record, {"email": "EmailAddress"}),
      **stated(
        name=non_empty_string(record.get("ContactPersonName")),
        # The landline first, then the mobile: many records carry only one.
        telephone=non_empty_string(record.get("Telephone")) or non_empty_string(record.get("MobilePhone")),
      ),
    },
  }


def _terms_of_payment_days(terms: Any) -> int | None:
  """termsOfPaymentDays: only Normal terms (type 0) are a number of days net. CurrentMonth counts from the month's end and
  the others are paid on the spot, so they keep the default."""
  if not isinstance(terms, dict) or terms.get("TermsOfPaymentTypeId") != 0:
    return None
  days = _stated_number(terms, "NumberOfDays")
  return int(days) if days is not None and days == days.to_integral_value() and 0 <= days <= 365 else None


def _email_addresses(value: Any) -> list[str] | None:
  """emailAddresses: the CC addresses a customer's invoice e-mails go to."""
  return [address for address in map(non_empty_string, value) if address] or None if isinstance(value, list) else None


def _invoice(raw: Raw, amounts: _Amounts, currency: str, document: DocumentState, payment: StatedPayment, status: str) -> Dto:
  """What the two registers' invoices share. eAccounting names the booking voucher on the invoice itself (`VoucherNumber`,
  "A329")."""
  total = amounts.total or Decimal(0)
  return {
    "id": js_str(nullish(raw.get("Id"), "")),
    "invoiceNumber": js_str(nullish(raw.get("InvoiceNumber"), "")),
    "issueDate": nullish(raw.get("InvoiceDate"), ""),
    **pick(raw, {"dueDate": "DueDate", "updatedAt": "ModifiedUtc"}),
    **stated(invoiceTypeCode=document.invoice_type_code, sourceVoucher=parse_source_voucher_ref(raw.get("VoucherNumber"))),
    "currencyCode": currency,
    "status": document.status or status,
    **document_totals(total, resolve_vat_triple(gross=total, vat=amounts.vat), currency),
    "paymentStatus": {
      "paid": payment.paid,
      "balance": amount(payment.balance, currency),
      **pick(raw, {"lastPaymentDate": "PaymentDate"}),
      "source": "balance" if raw.get("PaymentStatus") is None else "enum",
    },
    "_raw": raw,
  }


def _line(row: Raw, position: int, net: Decimal, currency: str) -> Dto:
  account = row.get("AccountNumber")
  return {
    "id": js_str(nullish(row.get("LineNumber"), position)),
    **pick(row, {"quantity": "Quantity"}),
    "lineExtensionAmount": amount(net, currency),
    **stated(accountNumber=None if account is None else js_str(account)),
  }


def _sales_line(row: Raw, position: int, currency: str) -> Dto:
  """The net falls back to unit price x quantity only when `AmountNoVat` is absent."""
  net = nullish(read_number(row, ["AmountNoVat"]), multiply_if_both_present(read_number(row, ["UnitPrice"]), read_number(row, ["Quantity"])))
  tax_percent = read_number(row, ["PercentVat"])
  vat = None if net is None else line_vat_from_percent(net, tax_percent)
  return {
    **_line(row, position, decimal(net), currency),
    **pick(row, {"description": "Text", "unitCode": "UnitAbbreviation", "articleNumber": "ArticleNumber"}),
    **stated(
      unitPrice=None if row.get("UnitPrice") is None else amount(decimal(read_number(row, ["UnitPrice"])), currency),
      taxPercent=tax_percent,
      taxAmount=None if vat is None else amount(vat, currency),
    ),
  }


def _supplier_line(row: Raw, position: int, currency: str) -> Dto:
  """One of the registration voucher's accounting rows, signed, debit positive. Among them are the payable and the VAT
  account, so neither the net nor the VAT can be summed off them."""
  net = round_ore(subtract(decimal(read_number(row, ["DebetAmount"])), decimal(read_number(row, ["CreditAmount"]))))
  return {**_line(row, position, net, currency), **pick(row, {"description": "TransactionText"})}


def map_visma_to_sales_invoice(raw: Raw) -> Dto:
  """mapVismaToSalesInvoice. A kreditfaktura carries no deduction: crediting a ROT, RUT or grön teknik invoice is outside
  what the migrated deduction step handles."""
  currency = nullish(raw.get("CurrencyCode"), "SEK")
  amounts = _sales_amounts(raw, currency)
  total, status = amounts.total or Decimal(0), raw.get("PaymentStatus")
  paid = amounts.remaining == 0 and total != 0 if status is None else status == _CUSTOMER_PAID
  document = document_state(issued=True, cancelled=raw.get("IsCancelled") is True, credit_flag=raw.get("IsCreditInvoice") is True, total=total)
  payment = StatedPayment(paid, _open_balance(status, paid, amounts.remaining, total))
  is_credit = document.invoice_type_code is not None
  green_technology = visma_deduction_kind(raw) == "gron_teknik"
  return {
    **_invoice(raw, amounts, currency, document, payment, _sales_status(raw, paid)),
    "supplier": _party(""),
    "customer": _party(nullish(raw.get("InvoiceCustomerName"), "")),
    "lines": [
      _sales_line(row, position, currency) | stated(householdWork=None if is_credit else visma_household_work(row, green_technology))
      for position, row in enumerate(nullish(raw.get("Rows"), []), 1)
    ],
    **stated(totalUnresolved=True if amounts.total is None else None, householdDeduction=None if is_credit else visma_household_deduction(raw)),
    **pick(raw, {"createdAt": "CreatedUtc"}),
  }


def map_visma_to_supplier_invoice(raw: Raw) -> Dto:
  """mapVismaToSupplierInvoice. SupplierInvoiceApi's lifecycle is `Status` (0 Draft, 1 Normal, 2 Deleted) and PaymentStatus,
  which settles what the list leaves out: a partly paid invoice without a RemainingAmount reports its whole total as open
  rather than an invented split. The API names no credited invoice, so a credit note lands unpaired."""
  currency = nullish(raw.get("CurrencyCode"), "SEK")
  amounts = _base_amounts(raw)
  total, status = decimal(amounts.total), raw.get("PaymentStatus")
  stated_paid = amounts.remaining == 0 and total != 0 if status is None else status in _SUPPLIER_SETTLED
  document = document_state(
    issued=raw.get("Status") != 0,
    payment_stated=status in _SUPPLIER_PAYMENT,
    cancelled=raw.get("Status") == 2,
    credit_flag=raw.get("IsCreditInvoice") is True,
    total=total,
  )
  payment = document_payment(document, total, StatedPayment(stated_paid, _open_balance(status, stated_paid, amounts.remaining, total)))
  return {
    **_invoice(raw, amounts, currency, document, payment, "paid" if payment.paid else "overdue" if status in _SUPPLIER_OVERDUE else "booked"),
    "supplier": _party(nullish(raw.get("SupplierName"), "")),
    "buyer": _party(""),
    "lines": [_supplier_line(row, position, currency) for position, row in enumerate(nullish(raw.get("Rows"), []), 1)],
  }


def _register_entry(raw: Raw, number_field: str, number_key: str, address: Mapping[str, str], country: str) -> Dto:
  """What the customer and the supplier register share."""
  return {
    "id": js_str(nullish(raw.get("Id"), "")),
    number_field: js_str(nullish(raw.get(number_key), "")),
    "party": _party(nullish(raw.get("Name"), ""), raw.get("CorporateIdentityNumber"), raw, address, country),
    "active": raw.get("IsActive") is not False,
    **stated(vatNumber=non_empty_string(raw.get("VatNumber"))),
    **pick(raw, {"note": "Note"}),
    "_raw": raw,
  }


def map_visma_to_customer(raw: Raw) -> Dto:
  """mapVismaToCustomer."""
  return {
    **_register_entry(raw, "customerNumber", "CustomerNumber", _CUSTOMER_ADDRESS, "InvoiceCountryCode"),
    "type": "private" if raw.get("IsPrivatePerson") is True else "company",
    **stated(
      invoiceEmailCcAddresses=_email_addresses(raw.get("EmailAddresses")),
      defaultPaymentTermsDays=_terms_of_payment_days(raw.get("TermsOfPayment")),
    ),
    **pick(raw, {"updatedAt": "ChangedUtc"}),
  }


def map_visma_to_supplier(raw: Raw) -> Dto:
  """mapVismaToSupplier."""
  return {
    **_register_entry(raw, "supplierNumber", "SupplierNumber", _SUPPLIER_ADDRESS, "CountryCode"),
    **pick(raw, {"bankAccount": "BankAccountNumber", "updatedAt": "ModifiedUtc"}),
    **stated(
      clearingNumber=non_empty_string(raw.get("Clearing")),
      bankGiro=non_empty_string(raw.get("BankgiroNumber")),
      plusGiro=non_empty_string(raw.get("PlusgiroNumber")),
      iban=non_empty_string(raw.get("BankIban")),
      bic=non_empty_string(raw.get("BankBic")),
      currencyCode=non_empty_string(raw.get("CurrencyCode")),
    ),
  }


def map_visma_to_accounting_account(raw: Raw) -> Dto:
  """mapVismaToAccountingAccount."""
  number, vat_code = raw.get("Number"), raw.get("VatCodeId")
  return {
    "accountNumber": js_str(nullish(number, "")),
    "name": nullish(raw.get("Name"), ""),
    **stated(type=bas_account_type(to_number(number)), vatCode=None if vat_code is None else js_str(vat_code)),
    "active": raw.get("IsActive") is not False,
    "_raw": raw,
  }


def _journal_row(row: Raw) -> Dto:
  return {
    "accountNumber": js_str(nullish(row.get("AccountNumber"), "")),
    "debit": decimal(read_number(row, ["DebitAmount"])),
    "credit": decimal(read_number(row, ["CreditAmount"])),
    **pick(row, {"accountName": "AccountName", "description": "Description"}),
  }


def map_visma_to_journal(raw: Raw) -> Dto:
  """mapVismaToJournal."""
  return {
    "id": js_str(nullish(raw.get("Id"), "")),
    "journalNumber": js_str(nullish(raw.get("VoucherNumber"), raw.get("Number"), "")),
    **pick(raw, {"description": "Description"}),
    "registrationDate": nullish(raw.get("VoucherDate"), ""),
    "entries": [_journal_row(row) for row in nullish(raw.get("Rows"), [])],
    "_raw": raw,
  }
