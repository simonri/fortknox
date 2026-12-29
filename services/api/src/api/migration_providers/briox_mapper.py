"""Briox documents as the migration's DTOs (port of src/lib/providers/briox/mapper.ts). Briox often serialises numbers as
strings ("250.00"), so every amount goes through read_number."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, Final

from api.common.js_error import js_str
from api.migration_providers.amounts import line_vat_from_percent, read_number, resolve_vat_triple
from api.migration_providers.document_state import DocumentState, StatedPayment, document_payment, document_state
from api.migration_providers.provider_dto import (
  Dto,
  Raw,
  amount,
  bas_account_type,
  company_party,
  decimal,
  document_totals,
  nested,
  nullish,
  pick,
  pick_first,
  sales_document_number,
  stated,
  stated_document_number,
  to_number,
)
from api.money import from_double

_NET_KEYS: Final = ("net_amount",)
_VAT_KEYS: Final = ("vat_amount", "total_vat", "vat")
"""The list payload has been seen without `net_amount`, and the VAT total is spelled inconsistently across Briox's
endpoints. None matching leaves the net and the VAT unknown: the gross as the net made the VAT 0."""


def _is_fully_paid(raw: Raw) -> bool:
  """The one reading of "settled", for the status and the paid flag alike. An absent balance is not a paid one."""
  if raw.get("status") == "paid" or raw.get("fully_paid") is True:
    return True
  total, balance = read_number(raw, ["total_amount"]), read_number(raw, ["balance"])
  return total is not None and total > 0 and balance is not None and balance <= 0


def _document_state(raw: Raw, total: Decimal) -> DocumentState:
  """Only a stated `status: 'draft'` counts as unissued, and a `booked` or `sent` flag beside it says otherwise: an issued
  invoice read as a draft is booked again. No Briox credit flag is known, so the negative total is the whole signal;
  `status: 'credited'` says the invoice has been credited, not that it is a credit note."""
  return document_state(
    issued=raw.get("status") != "draft" or raw.get("booked") is True or raw.get("sent") is True,
    payment_stated=raw.get("fully_paid") is True,
    cancelled=raw.get("status") == "cancelled",
    credit_flag=False,
    total=total,
  )


def _invoice_status(raw: Raw, paid: bool) -> str:
  status = raw.get("status")
  if status == "credited":
    return "credited"
  if paid:
    return "paid"
  if status == "booked" or raw.get("booked") is True:
    return "booked"
  if status == "sent" or raw.get("sent") is True:
    return "sent"
  return "overdue" if status == "overdue" else "draft"


def _invoice(raw: Raw, line: Callable[[Raw, int, str], Dto]) -> Dto:
  """What the two registers' invoices share. An absent balance is the whole total outstanding, never 0."""
  currency = nullish(raw.get("currency_code"), "SEK")
  total = decimal(read_number(raw, ["total_amount"]))
  document = _document_state(raw, total)
  fully_paid = _is_fully_paid(raw)
  balance = Decimal(0) if fully_paid else nullish(read_number(raw, ["balance"]), total)
  payment = document_payment(document, total, StatedPayment(paid=fully_paid, balance=balance))
  return {
    "id": js_str(nullish(raw.get("id"), "")),
    "issueDate": nullish(raw.get("invoice_date"), ""),
    **pick(raw, {"dueDate": "due_date", "updatedAt": "modified_date"}),
    **stated(invoiceTypeCode=document.invoice_type_code),
    "currencyCode": currency,
    "status": document.status or _invoice_status(raw, payment.paid),
    "lines": [line(row, position, currency) for position, row in enumerate(nullish(raw.get("rows"), []), 1)],
    **document_totals(total, resolve_vat_triple(gross=total, net=read_number(raw, _NET_KEYS), vat=read_number(raw, _VAT_KEYS)), currency),
    "paymentStatus": {"paid": payment.paid, "balance": amount(payment.balance, currency)},
    "_raw": raw,
  }


def _supplier_line(row: Raw, position: int, currency: str) -> Dto:
  account = row.get("account_number")
  return {
    "id": js_str(nullish(row.get("id"), position)),
    **pick(row, {"description": "description"}),
    **stated(
      quantity=read_number(row, ["quantity"]),
      unitPrice=None if row.get("price") is None else amount(decimal(read_number(row, ["price"])), currency),
      accountNumber=None if account is None else js_str(account),
    ),
    "lineExtensionAmount": amount(decimal(read_number(row, ["total"])), currency),
  }


def _sales_line(row: Raw, position: int, currency: str) -> Dto:
  """Briox states the rate per row but not the money, which the booking engine sums to post 2611."""
  net, tax_percent = read_number(row, ["total"]), read_number(row, ["vat_rate"])
  vat = None if net is None else line_vat_from_percent(net, tax_percent)
  return {
    **_supplier_line(row, position, currency),
    **pick(row, {"unitCode": "unit", "articleNumber": "article_number", "itemName": "description"}),
    **stated(taxPercent=tax_percent, taxAmount=None if vat is None else amount(vat, currency)),
  }


def _party(name: Any, org_number: Any = None) -> Dto:
  return {**company_party(name, org_number), "contact": {}}


def map_briox_to_sales_invoice(raw: Raw) -> Dto:
  """mapBrioxToSalesInvoice."""
  dto = _invoice(raw, _sales_line)
  return {
    **dto,
    "invoiceNumber": sales_document_number(raw.get("invoice_number"), raw.get("id"), dto["status"]),
    "supplier": _party(""),
    "customer": _party(nullish(raw.get("customer_name"), ""), raw.get("customer_org_number")),
    **pick(raw, {"paymentTerms": "payment_terms", "note": "remarks", "buyerReference": "your_reference", "orderReference": "your_order_number"}),
  }


def map_briox_to_supplier_invoice(raw: Raw) -> Dto:
  """mapBrioxToSupplierInvoice."""
  return {
    **_invoice(raw, _supplier_line),
    "invoiceNumber": stated_document_number(raw.get("invoice_number")),
    "supplier": _party(nullish(raw.get("supplier_name"), ""), raw.get("supplier_org_number")),
    "buyer": _party(""),
    **pick(raw, {"ocrNumber": "ocr"}),
  }


def _register_entry(raw: Raw, number_field: str, number_key: str) -> Dto:
  """What the customer and the supplier register share."""
  terms = raw.get("payment_terms_days")
  return {
    "id": js_str(nullish(raw.get("id"), "")),
    number_field: js_str(nullish(raw.get(number_key), raw.get("id"), "")),
    "party": {
      **company_party(nullish(raw.get("name"), ""), raw.get("org_number")),
      "postalAddress": {
        **pick_first(raw, "streetName", "address1", "address"),
        **pick(raw, {"additionalStreetName": "address2", "cityName": "city", "countryCode": "country"}),
        **pick_first(raw, "postalZone", "zip_code", "postal_code"),
      },
      "contact": pick(raw, {"email": "email", "telephone": "phone"}),
    },
    "active": raw.get("active") is not False,
    **stated(defaultPaymentTermsDays=None if terms is None else from_double(to_number(terms))),
    **pick(raw, {"vatNumber": "vat_number", "note": "note", "updatedAt": "modified_date"}),
    "_raw": raw,
  }


def map_briox_to_customer(raw: Raw) -> Dto:
  """mapBrioxToCustomer."""
  return {**_register_entry(raw, "customerNumber", "customer_number"), "type": "private" if raw.get("type") == "private" else "company"}


def map_briox_to_supplier(raw: Raw) -> Dto:
  """mapBrioxToSupplier."""
  accounts = {"bankAccount": "bank_account", "bankGiro": "bank_giro", "plusGiro": "plus_giro"}
  return {**_register_entry(raw, "supplierNumber", "supplier_number"), **pick(raw, accounts)}


def _journal_row(row: Raw) -> Dto:
  return {
    "accountNumber": js_str(nullish(row.get("account"), row.get("account_number"), "")),
    **pick(row, {"accountName": "account_name"}),
    "debit": from_double(to_number(row.get("debit"))),
    "credit": from_double(to_number(row.get("credit"))),
    **pick_first(row, "transactionDate", "transactiondate", "transaction_date"),
    **pick_first(row, "description", "transactioninfo", "description"),
  }


def map_briox_to_journal(raw: Raw) -> Dto:
  """mapBrioxToJournal. The detail endpoint returns the rows as `journal_rows`; the list endpoint omits them."""
  year = nullish(raw.get("year"), raw.get("financial_year"))
  return {
    "id": js_str(nullish(raw.get("id"), "")),
    "journalNumber": js_str(nullish(raw.get("id"), raw.get("journal_number"), "")),
    **stated(series={"id": js_str(raw["series"])} if raw.get("series") else None, fiscalYear=None if year is None else from_double(to_number(year))),
    **pick_first(raw, "description", "descr", "description"),
    "registrationDate": nullish(raw.get("transactiondate"), raw.get("journal_date"), raw.get("date"), ""),
    "entries": [_journal_row(row) for row in nullish(raw.get("journal_rows"), raw.get("journalrows"), [])],
    "_raw": raw,
  }


def map_briox_to_accounting_account(raw: Raw) -> Dto:
  """mapBrioxToAccountingAccount: `id` is the account number, `description` its name, and `active` is "1" or "0"."""
  number = nullish(raw.get("id"), raw.get("account_number"), raw.get("number"))
  vat_code, balance = raw.get("vat_code"), raw.get("incoming_balance")
  return {
    "accountNumber": js_str(nullish(number, "")),
    "name": nullish(raw.get("description"), raw.get("name"), ""),
    **stated(
      type=bas_account_type(to_number(number)),
      vatCode=None if vat_code is None else js_str(vat_code),
      balanceCarriedForward=None if balance is None else from_double(to_number(balance)),
    ),
    "active": raw.get("active") not in (False, "0"),
    "_raw": raw,
  }


def map_briox_to_company_information(raw: Raw) -> Dto:
  """mapBrioxToCompanyInformation. /user/info answers `{info: {company_name, accounts: [...]}}`."""
  info = raw if raw.get("info") is None else nested(raw, "info")
  accounts = info.get("accounts")
  account = accounts[0] if isinstance(accounts, list) and accounts and isinstance(accounts[0], dict) else {}
  address = nested(account, "address")
  name = nullish(info.get("company_name"), account.get("database_label"), "")
  contacts = {"email": "email", "telephone": "phone"}
  return {
    "companyName": name,
    **pick(account, {"organizationNumber": "organization_number"}),
    "legalEntity": {"registrationName": name, **pick(account, {"companyId": "organization_number"}), "companyIdSchemeId": "SE:ORGNR"},
    "address": {
      **pick(address, {"streetName": "addressline1", "additionalStreetName": "addressline2", "cityName": "city", "postalZone": "zip"}),
      **pick_first(address, "countryCode", "countrycode", "country"),
    },
    "contact": {
      **pick(info, contacts),
      **{field: account[key] for field, key in contacts.items() if account.get(key) is not None},
      **pick(account, {"website": "website"}),
    },
    "_raw": raw,
  }
