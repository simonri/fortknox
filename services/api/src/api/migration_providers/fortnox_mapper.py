"""Fortnox documents as the migration's DTOs (port of src/lib/providers/fortnox/mapper.ts; the company is
company_information's).

Fortnox splits its invoice payloads in two. The register lists answer with a short form: number, dates, party, `Total`,
`Balance` and the status flags, but no `Net`, `TotalVAT` or rows, which only the detail form of one document carries. A
list form mapped as if complete gave every migrated invoice 0 kr moms, so "absent" stays distinguishable from "zero"."""

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Final, Literal

from api.bookkeeping.gross_split import split_gross_vat
from api.common.js_error import js_str, js_trim
from api.migration_providers.amounts import line_vat_from_percent, read_number, resolve_vat_triple
from api.migration_providers.company_information import map_fortnox_to_company_information as map_fortnox_to_company_information
from api.migration_providers.document_state import DocumentState, StatedPayment, document_payment, document_state
from api.migration_providers.fortnox_supplier_invoice_voucher import fortnox_supplier_invoice_booking_parts
from api.migration_providers.provider_dto import (
  Dto,
  Raw,
  amount,
  bas_account_type,
  company_party,
  decimal,
  document_totals,
  nullish,
  pick,
  stated,
  subtract,
  to_number,
)
from api.migration_providers.source_voucher import source_voucher_from_parts
from api.money import ORE_TOLERANCE, from_double, js_math_round, round_ore, to_double

_NET_KEYS: Final = ("Net",)
_VAT_KEYS: Final = ("TotalVAT",)

_CUSTOMER_EMAIL: Final = ("EmailInvoice", "Email")
"""A customer's invoices go to EmailInvoice; Email, the general contact, is the fallback and never overrides it."""
_SUPPLIER_EMAIL: Final = ("Email",)

_HEADER_CHARGES: Final = (
  ("freight", "Freight", "FreightVAT", "Frakt"),
  ("administration-fee", "AdministrationFee", "AdministrationFeeVAT", "Administrationsavgift"),
)


def _net_of_vat(value: Decimal, vat_included: bool, rate_percent: Decimal | None) -> Decimal:
  """A row amount net of VAT. With the invoice-level `VATIncluded` the row's `Price` and `Total` are what the customer saw,
  VAT inside. Without a stated rate the amount cannot be split and is returned as it is; the consumer's rows-versus-header
  check reports the disagreement."""
  if not vat_included or rate_percent is None:
    return value
  percent = to_double(rate_percent)
  _, net = split_gross_vat(to_double(value), percent / 100 if percent > 1 else percent)
  return from_double(net)


def _non_empty(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


def _first_non_empty(raw: Raw, keys: Sequence[str]) -> str | None:
  return nullish(*(_non_empty(raw.get(key)) for key in keys))


def _terms_of_payment_days(code: Any) -> int | None:
  """The days of a terms-of-payment code. The field holds the code of an entry in the company's register, and Fortnox's own
  codes are the day count itself ("0", "10", "30"). Any other code ("K") does not say its days."""
  if isinstance(code, bool) or not isinstance(code, str | int | float | Decimal):
    return None
  text = js_trim(js_str(code))
  return int(text) if re.fullmatch(r"[0-9]{1,3}", text) and int(text) <= 365 else None


def _email_addresses(raw: Raw, field: str, key: str) -> Dto:
  """A copy field's addresses, each once whatever its case; left out when the payload does not carry the field."""
  if key not in raw:
    return {}
  value = raw[key]
  texts = value if isinstance(value, list) else [value]
  addresses: dict[str, str] = {}
  for part in (part for text in texts if isinstance(text, str) for part in re.split(r"[\n,;]+", text)):
    if address := js_trim(part):
      addresses.setdefault(address.lower(), address)
  return {field: list(addresses.values())}


def _is_fully_paid(raw: Raw) -> bool:
  """The one reading of "settled", for the status and the paid flag alike. Not strictly 0, so a residual öre still reads as
  paid; an absent Balance (the supplier list may omit it) does not."""
  return raw.get("FullyPaid") is True or (raw.get("Balance") is not None and to_number(raw["Balance"]) <= 0)


def fortnox_supplier_invoice_settled(raw: Raw) -> bool:
  """fortnoxSupplierInvoiceSettled: whether a supplier invoice or credit note's stated Balance is zero to the öre. Not
  "fully paid": a credit note's balance is never positive, so a part-refunded one would read as paid. An absent Balance
  says nothing and is not settled."""
  balance = read_number(raw, ["Balance"])
  return balance is not None and abs(balance) < ORE_TOLERANCE


def _is_cancelled(raw: Raw) -> bool:
  """The supplier list form spells cancellation `Cancel`, every detail form `Cancelled`."""
  return raw.get("Cancel") is True or raw.get("Cancelled") is True


def _is_flagged_credit(raw: Raw) -> bool:
  """Fortnox's reference describes `Credit` as a boolean, its schema types it as a string, and only the detail form has it.
  Both spellings are read; the negative total covers the list form (document_state)."""
  flag = raw.get("Credit")
  return flag is True or (isinstance(flag, str) and js_trim(flag).lower() == "true")


def _document_state(raw: Raw, total: Decimal) -> DocumentState:
  """Never issued only when `Sent` and `Booked` are both stated false: a payload that omits them (the supplier forms have no
  `Sent`) says nothing."""
  return document_state(
    issued=not (raw.get("Sent") is False and raw.get("Booked") is False),
    payment_stated=raw.get("FullyPaid") is True,
    cancelled=_is_cancelled(raw),
    credit_flag=_is_flagged_credit(raw),
    total=total,
  )


def fortnox_supplier_invoice_not_open(raw: Raw) -> Literal["cancelled", "unbooked", "paid"] | None:
  """fortnoxSupplierInvoiceNotOpen: why a listed supplier invoice is not an open payable, None when it is one.

  Read from the list form's own fields, not from Fortnox's `?filter=unpaid`, which came back empty for a company with five
  booked, unpaid supplier invoices. An unbooked one has no verifikat in the imported ledger, so 2440 would not agree with
  the register. An absent Balance says nothing and is kept; a negative one is an open credit."""
  if _is_cancelled(raw):
    return "cancelled"
  if raw.get("Booked") is False:
    return "unbooked"
  return "paid" if fortnox_supplier_invoice_settled(raw) else None


def _credited_invoice_ref(raw: Raw, reference_key: str, own_number_key: str) -> Dto | None:
  """The invoice a credit invoice credits. Fortnox documents the field as the debit invoice's side of the link; that the
  credit invoice carries the debit invoice's number in it is not confirmed against a live payload. So a reference to the
  document itself is dropped, and the importer pairs only with a different invoice that exists under the number, never by
  amount. "0" or 0 is none."""
  value = raw.get(reference_key)
  if isinstance(value, bool) or not isinstance(value, str | int | float | Decimal):
    return None
  reference = js_trim(js_str(value))
  if reference in ("", "0", js_str(nullish(raw.get(own_number_key), ""))):
    return None
  return {"id": reference, "invoiceNumber": reference}


def _invoice_status(raw: Raw, paid: bool) -> str:
  if paid:
    return "paid"
  if raw.get("Booked") is True:
    return "booked"
  return "sent" if raw.get("Sent") is True else "draft"


def _party(name: Any, org_number: Any = None, address: Raw | None = None, email_fields: Sequence[str] = _CUSTOMER_EMAIL) -> Dto:
  """`address` is the record itself. It names its country twice, CountryCode ("DE") and Country, the name Fortnox shows
  ("Tyskland"); an invoice carries only the name. A single record names its number Phone1, the lists the same one Phone,
  and a card may have only Phone2."""
  party = company_party(name, org_number)
  if address is None:
    return {**party, "contact": {}}
  return {
    **party,
    "postalAddress": {
      **pick(address, {"streetName": "Address1", "additionalStreetName": "Address2", "cityName": "City", "postalZone": "ZipCode"}),
      **stated(countryCode=_first_non_empty(address, ("CountryCode", "Country"))),
    },
    "contact": stated(
      name=_first_non_empty(address, ("YourReference",)),
      email=_first_non_empty(address, email_fields),
      telephone=_first_non_empty(address, ("Phone1", "Phone", "Phone2")),
    ),
  }


def _header_charge_lines(raw: Raw, vat_included: bool, currency: str) -> list[Dto]:
  """Freight and the administration fee as rows. Fortnox keeps them on the header, where `Net` excludes them while `TotalVAT`
  and `Total` include them, so without these the rows sum to less than the header by exactly the charge. The charge is
  gross when VATIncluded, net otherwise, and its VAT field is an amount, not a rate."""
  lines: list[Dto] = []
  for line_id, amount_key, vat_key, description in _HEADER_CHARGES:
    charge = read_number(raw, [amount_key])
    if not charge:
      continue
    vat = decimal(read_number(raw, [vat_key]))
    net = round_ore(subtract(charge, vat)) if vat_included else charge
    lines.append(
      {
        "id": line_id,
        "description": description,
        "quantity": Decimal(1),
        "unitPrice": amount(net, currency),
        "lineExtensionAmount": amount(net, currency),
        "taxPercent": from_double(js_math_round(to_double(vat) / to_double(net) * 100)) if net else Decimal(0),
        "taxAmount": amount(vat, currency),
        "itemName": description,
      }
    )
  return lines


def _line(row: Raw, position: int, currency: str, net: Decimal, account_key: str) -> Dto:
  """What the two registers' rows share. Fortnox states the rate per row but not the money, which the booking engine sums to
  post 2611."""
  tax_percent, account = read_number(row, ["VAT"]), row.get(account_key)
  vat = line_vat_from_percent(net, tax_percent)
  return {
    "id": js_str(nullish(row.get("RowId"), position)),
    **pick(row, {"description": "Description", "articleNumber": "ArticleNumber"}),
    "lineExtensionAmount": amount(net, currency),
    **stated(
      taxPercent=tax_percent,
      taxAmount=None if vat is None else amount(vat, currency),
      accountNumber=None if account is None else js_str(account),
    ),
  }


def _sales_line(row: Raw, position: int, currency: str, vat_included: bool) -> Dto:
  """The net the row states itself comes first. The quantity is serialised as a string ("14")."""
  tax_percent = read_number(row, ["VAT"])
  net = read_number(row, ["TotalExcludingVAT"])
  if net is None:
    net = _net_of_vat(decimal(read_number(row, ["Total"])), vat_included, tax_percent)
  price, unit_price = read_number(row, ["Price"]), read_number(row, ["PriceExcludingVAT"])
  if unit_price is None and price is not None:
    unit_price = _net_of_vat(price, vat_included, tax_percent)
  return {
    **_line(row, position, currency, net, "AccountNumber"),
    **pick(row, {"unitCode": "Unit", "itemName": "Description"}),
    **stated(quantity=read_number(row, ["DeliveredQuantity"]), unitPrice=None if unit_price is None else amount(unit_price, currency)),
  }


def _supplier_line(row: Raw, position: int, currency: str) -> Dto:
  return {
    **_line(row, position, currency, decimal(read_number(row, ["Total"])), "Account"),
    **pick(row, {"quantity": "Quantity"}),
    **stated(unitPrice=None if row.get("Price") is None else amount(decimal(read_number(row, ["Price"])), currency)),
  }


def _invoice(raw: Raw, number_key: str, credit_reference_key: str) -> Dto:
  """What the two registers' invoices share. An absent Balance is the whole total outstanding, never 0; the amounts keep the
  sign Fortnox states, negative on a credit invoice."""
  currency = nullish(raw.get("Currency"), "SEK")
  total = decimal(read_number(raw, ["Total"]))
  document = _document_state(raw, total)
  fully_paid = _is_fully_paid(raw)
  balance = Decimal(0) if fully_paid else nullish(read_number(raw, ["Balance"]), total)
  payment = document_payment(document, total, StatedPayment(paid=fully_paid, balance=balance))
  return {
    "id": js_str(nullish(raw.get(number_key), "")),
    "issueDate": nullish(raw.get("InvoiceDate"), ""),
    **pick(raw, {"dueDate": "DueDate", "updatedAt": "@LastModified"}),
    **stated(
      invoiceTypeCode=document.invoice_type_code,
      creditedInvoiceRef=_credited_invoice_ref(raw, credit_reference_key, number_key) if document.invoice_type_code else None,
    ),
    "currencyCode": currency,
    "status": document.status or _invoice_status(raw, payment.paid),
    **document_totals(total, resolve_vat_triple(gross=total, net=read_number(raw, _NET_KEYS), vat=read_number(raw, _VAT_KEYS)), currency),
    "paymentStatus": {"paid": payment.paid, "balance": amount(payment.balance, currency)},
    "_raw": raw,
  }


def map_fortnox_to_sales_invoice(raw: Raw) -> Dto:
  """mapFortnoxToSalesInvoice. VoucherYear is not read: the invoice date resolves the fiscal year on our side, and the
  source's year id is not ours."""
  dto = _invoice(raw, "DocumentNumber", "CreditInvoiceReference")
  currency, vat_included = dto["currencyCode"], raw.get("VATIncluded") is True
  rows = nullish(raw.get("InvoiceRows"), [])
  org_number = raw.get("OrganisationNumber")
  return {
    **dto,
    "invoiceNumber": dto["id"],
    "supplier": _party(nullish(raw.get("CompanyName"), ""), org_number),
    "customer": _party(nullish(raw.get("CustomerName"), ""), org_number, raw),
    "lines": [_sales_line(row, position, currency, vat_included) for position, row in enumerate(rows, 1)] + _header_charge_lines(raw, vat_included, currency),
    **pick(raw, {"paymentTerms": "TermsOfPayment", "note": "Remarks", "buyerReference": "YourReference", "orderReference": "YourOrderNumber"}),
    **stated(sourceVoucher=source_voucher_from_parts(raw.get("VoucherSeries"), raw.get("VoucherNumber"))),
  }


def map_fortnox_to_supplier_invoice(raw: Raw) -> Dto:
  """mapFortnoxToSupplierInvoice. Fortnox numbers every supplier invoice itself (`GivenNumber`, the löpnummer), and the record
  id is that. The number the supplier printed is `InvoiceNumber`; an invoice without one gets none, never the löpnummer."""
  dto = _invoice(raw, "GivenNumber", "CreditReference")
  number = raw.get("InvoiceNumber")
  booking = fortnox_supplier_invoice_booking_parts(raw)
  rows = nullish(raw.get("SupplierInvoiceRows"), [])
  return {
    **dto,
    "invoiceNumber": js_trim(js_str(number)) if isinstance(number, str | int | float | Decimal) and not isinstance(number, bool) else "",
    "supplier": _party(nullish(raw.get("SupplierName"), ""), raw.get("OrganisationNumber")),
    "buyer": _party(""),
    "lines": [_supplier_line(row, position, dto["currencyCode"]) for position, row in enumerate(rows, 1)],
    **pick(raw, {"ocrNumber": "OCR"}),
    **stated(sourceVoucher=source_voucher_from_parts(booking.series, booking.number) if booking else None),
  }


def _register_entry(raw: Raw, number_field: str, number_key: str, email_fields: Sequence[str]) -> Dto:
  """What the customer and the supplier register share."""
  number = js_str(nullish(raw.get(number_key), ""))
  return {
    "id": number,
    number_field: number,
    "party": _party(nullish(raw.get("Name"), ""), raw.get("OrganisationNumber"), raw, email_fields),
    "active": raw.get("Active") is not False,
    **pick(raw, {"vatNumber": "VATNumber", "note": "Comments", "updatedAt": "@LastModified"}),
    **stated(defaultPaymentTermsDays=_terms_of_payment_days(raw.get("TermsOfPayment"))),
    "_raw": raw,
  }


def map_fortnox_to_customer(raw: Raw) -> Dto:
  """mapFortnoxToCustomer."""
  return {
    **_register_entry(raw, "customerNumber", "CustomerNumber", _CUSTOMER_EMAIL),
    "type": "private" if raw.get("Type") == "PRIVATE" else "company",
    **_email_addresses(raw, "invoiceEmailCcAddresses", "EmailInvoiceCC"),
    **_email_addresses(raw, "invoiceEmailBccAddresses", "EmailInvoiceBCC"),
  }


def map_fortnox_to_supplier(raw: Raw) -> Dto:
  """mapFortnoxToSupplier."""
  return {
    **_register_entry(raw, "supplierNumber", "SupplierNumber", _SUPPLIER_EMAIL),
    **pick(raw, {"bankAccount": "BankAccountNumber", "bankGiro": "BG", "plusGiro": "PG"}),
    **stated(
      clearingNumber=_non_empty(raw.get("ClearingNumber")),
      iban=_non_empty(raw.get("IBAN")),
      bic=_non_empty(raw.get("BIC")),
      currencyCode=_non_empty(raw.get("Currency")),
      defaultExpenseAccount=_non_empty(raw.get("PreDefinedAccount")),
    ),
  }


def _journal_row(row: Raw) -> Dto:
  return {
    "accountNumber": js_str(nullish(row.get("Account"), "")),
    "debit": decimal(read_number(row, ["Debit"])),
    "credit": decimal(read_number(row, ["Credit"])),
    **pick(row, {"accountName": "AccountDescription", "transactionDate": "TransactionDate", "description": "Description"}),
  }


def map_fortnox_to_journal(raw: Raw) -> Dto:
  """mapFortnoxToJournal."""
  series, number, year = raw.get("VoucherSeries"), js_str(nullish(raw.get("VoucherNumber"), "")), raw.get("Year")
  return {
    "id": f"{js_str(nullish(series, ''))}-{number}",
    "journalNumber": number,
    **stated(
      series={"id": js_str(series), **pick(raw, {"description": "VoucherSeriesDescription"})} if series else None,
      fiscalYear=None if year is None else from_double(to_number(year)),
    ),
    **pick(raw, {"description": "Description"}),
    "registrationDate": nullish(raw.get("TransactionDate"), ""),
    "entries": [_journal_row(row) for row in nullish(raw.get("VoucherRows"), [])],
    "_raw": raw,
  }


def map_fortnox_to_accounting_account(raw: Raw) -> Dto:
  """mapFortnoxToAccountingAccount."""
  number, sru = raw.get("Number"), raw.get("SRU")
  return {
    "accountNumber": js_str(nullish(number, "")),
    "name": nullish(raw.get("Description"), ""),
    **stated(type=bas_account_type(to_number(number)), sruCode=None if sru is None else js_str(sru)),
    **pick(raw, {"vatCode": "VATCode", "balanceBroughtForward": "BalanceBroughtForward", "balanceCarriedForward": "BalanceCarriedForward"}),
    "active": raw.get("Active") is not False,
    "_raw": raw,
  }
