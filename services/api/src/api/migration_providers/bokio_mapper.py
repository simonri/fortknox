"""Bokio documents as the migration's DTOs (port of src/lib/providers/bokio/mapper.ts).

The payloads are those of Bokio's published company-api spec (github.com/bokio/bokio-api), which its live API has
repeatedly differed from."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Final

from api.common.js_error import js_slice, js_str, js_trim
from api.common.js_regex import js_re
from api.common.zod import MAX_SAFE_INTEGER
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
  nullish,
  pick,
  sales_document_number,
  stated,
  stated_document_number,
  subtract,
  to_number,
)
from api.money import from_double

_VAT_KEYS: Final = ("totalTax", "totalVat", "vatAmount", "taxAmount")
"""`totalTax` is absent from the supplier invoice payload in practice; these are the spellings seen across Bokio's
endpoints. None matching leaves the VAT unknown, which the migration reports, rather than zero, which it cannot see."""

_INVOICE_STATUSES: Final = {
  "paid": "paid",
  "overpaid": "paid",
  "overdue": "overdue",
  "published": "sent",
  "underpaid": "sent",
  "credited": "credited",
}
"""Bokio's sales `invoice.status`, lowercased; anything else is a draft. `credited` is an invoice a credit note has been
issued against, while `credit` says the row IS a credit document (map_bokio_to_sales_invoice). Never for supplier
invoices: they carry no status, so each would read as a draft."""

_UNIT_TYPES: Final = {
  "unspecified": "",
  "piece": "st",
  "hour": "tim",
  "minute": "min",
  "day": "dag",
  "week": "vecka",
  "month": "månad",
  "year": "år",
  "gram": "g",
  "kilogram": "kg",
  "ton": "ton",
  "liter": "l",
  "millimeter": "mm",
  "centimeter": "cm",
  "meter": "m",
  "kilometer": "km",
  "mile": "mil",
  "meterSquared": "kvm",
  "meterCubic": "m3",
  "hectar": "ha",
  "megabyte": "MB",
  "gigabyte": "GB",
  "words": "ord",
}
"""Bokio's `unitType` enum as the unit stored and printed: the Swedish codes the invoice editor offers, else the
conventional abbreviation. `mile` is the Scandinavian mil, and `unspecified` is no unit at all, not "st"."""

_CUSTOM_UNIT_MAX_LENGTH: Final = 32
"""The cap invoice_items.unit has through the API."""

_WHITESPACE: Final = js_re(r"\s+")
_ADDRESS: Final = {"streetName": "line1", "additionalStreetName": "line2", "cityName": "city", "postalZone": "postalCode", "countryCode": "country"}
_LINE_TYPES: Final = {"descriptionOnlyItem": "text", "salesItem": "product"}


def is_bokio_credit_note_payload(raw: Any) -> bool:
  """isBokioCreditNotePayload: Bokio's `creditNote` schema rather than its `invoice`. The shape is checked rather than the
  endpoint, because the same mapper re-maps the detail form during hydration, and a credit note re-mapped as an invoice
  would lose its type code."""
  return isinstance(raw, dict) and ("creditDate" in raw or isinstance(raw.get("invoiceRef"), dict))


def _party(name: Any, org_number: Any = None, address: Any = None) -> Dto:
  return {**company_party(name, org_number), **stated(postalAddress=pick(address, _ADDRESS) if isinstance(address, dict) else None)}


def bokio_unit(line: Raw) -> str | None:
  """bokioUnit: a line item's unit, None when it states none (the importer then applies its own default); "" is a stated
  "no unit". `custom` carries its text in `customUnitType`, and a value the table does not know is kept as sent."""
  unit_type = line.get("unitType")
  if not isinstance(unit_type, str):
    return None
  if unit_type == "custom":
    custom = line.get("customUnitType")
    return js_trim(js_slice(_WHITESPACE.sub(" ", js_trim(custom)), _CUSTOM_UNIT_MAX_LENGTH)) if isinstance(custom, str) else ""
  return _UNIT_TYPES.get(unit_type, unit_type)


def _is_safe_integer(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and abs(value) <= MAX_SAFE_INTEGER and value == int(value)


def _lines_in_print_order(lines: Sequence[Raw]) -> Sequence[Raw]:
  """Sales line items in the order Bokio prints them. A line has no position, and the API serves an invoice nobody
  rearranged now in ascending id (the printed order), now in strictly descending id, so that one order is turned round;
  any other is the user's own and kept. Lines arranged in exactly reverse creation order are misread."""
  ids = [line.get("id") for line in lines]
  if len(ids) < 2 or not all(map(_is_safe_integer, ids)):
    return lines
  descending = all(before > after for before, after in zip(ids, ids[1:], strict=False))
  return lines[::-1] if descending else lines


def _line(line: Raw, position: int, currency: str) -> Dto:
  """What the sales and supplier invoices' line items share. The line's `discount` is not applied: the header totals are
  Bokio's own, which include it."""
  unit_price = read_number(line, ["unitPrice"])
  quantity = read_number(line, ["quantity"])
  total = multiply_if_both_present(unit_price, quantity)
  tax_percent = read_number(line, ["taxRate"])
  vat = None if total is None else line_vat_from_percent(total, tax_percent)
  return {
    "id": js_str(nullish(line.get("id"), position)),
    **pick(line, {"description": "description"}),
    **stated(
      quantity=quantity,
      unitCode=bokio_unit(line),
      unitPrice=None if unit_price is None else amount(unit_price, currency),
      taxPercent=tax_percent,
      taxAmount=None if vat is None else amount(vat, currency),
    ),
    "lineExtensionAmount": amount(decimal(total), currency),
  }


def _sales_line(line: Raw, position: int, currency: str) -> Dto:
  """`itemType` states the row kind; absent or unknown, the importer infers a text row from its missing amounts. `itemRef`
  is not carried: Bokio's item register is not imported."""
  return {**_line(line, position, currency), **stated(lineType=_LINE_TYPES.get(js_str(line.get("itemType"))))}


def _sales_document(raw: Raw, document: DocumentState, payment: StatedPayment, *, lifecycle: str, date_key: str) -> Dto:
  """What the invoices and the credit notes share."""
  currency = nullish(raw.get("currency"), "SEK")
  total = decimal(raw.get("totalAmount"))
  payment = document_payment(document, total, payment)
  status = document.status or lifecycle
  lines = _lines_in_print_order(nullish(raw.get("lineItems"), []))
  return {
    "id": js_str(nullish(raw.get("id"), "")),
    "invoiceNumber": sales_document_number(raw.get("invoiceNumber"), raw.get("id"), status),
    "issueDate": nullish(raw.get(date_key), ""),
    **pick(raw, {"dueDate": "dueDate"}),
    **stated(invoiceTypeCode=document.invoice_type_code),
    "currencyCode": currency,
    "status": status,
    "supplier": _party(""),
    "customer": _party(nullish((raw.get("customerRef") or {}).get("name"), "")),
    "lines": [_sales_line(line, position, currency) for position, line in enumerate(lines, 1)],
    **document_totals(total, resolve_vat_triple(gross=total, vat=read_number(raw, _VAT_KEYS)), currency),
    "paymentStatus": {"paid": payment.paid, "balance": amount(payment.balance, currency)},
    "_raw": raw,
  }


def _status(raw: Raw) -> str | None:
  status = raw.get("status")
  return None if status is None else status.lower()


def _stated_payment(raw: Raw) -> StatedPayment:
  total, paid = decimal(raw.get("totalAmount")), decimal(raw.get("paidAmount"))
  return StatedPayment(paid=paid >= total and total > 0, balance=subtract(total, paid))


def map_bokio_to_sales_invoice(raw: Raw) -> Dto:
  """mapBokioToSalesInvoice. The fetcher applies this one mapper to every sales document, list form and detail form alike,
  so a payload in the `creditNote` shape goes to map_bokio_to_credit_note.

  An /invoices row Bokio labels `credit` is a credit document, in magnitudes like everything Bokio sends. Bokio's enum
  saying paid settles the invoice as its amount does, even beside a `paidAmount` that is absent or short."""
  if is_bokio_credit_note_payload(raw):
    return map_bokio_to_credit_note(raw)
  status = _status(raw)
  document = document_state(
    issued=status != "draft",
    cancelled=status == "cancelled",
    credit_flag=status == "credit",
    total=decimal(raw.get("totalAmount")),
  )
  lifecycle = _INVOICE_STATUSES.get(status or "", "draft")
  payment = StatedPayment(paid=True, balance=Decimal(0)) if lifecycle == "paid" else _stated_payment(raw)
  return _sales_document(raw, document, payment, lifecycle=lifecycle, date_key="invoiceDate")


def _credited_invoice(raw: Raw) -> Dto | None:
  invoice = raw.get("invoiceRef") or {}
  reference = {key: value for key in ("id", "invoiceNumber") if isinstance(value := invoice.get(key), str) and value}
  return reference or None


def map_bokio_to_credit_note(raw: Raw) -> Dto:
  """mapBokioToCreditNote (GET /companies/{companyId}/credit-notes): `invoiceNumber` is the credit note's own, null while
  it is a draft, and `invoiceRef` the invoice it credits. The amounts are magnitudes and stay so: the importer applies
  the sign once, for every provider."""
  document = document_state(issued=_status(raw) != "draft", cancelled=False, credit_flag=True, total=decimal(raw.get("totalAmount")))
  dto = _sales_document(raw, document, _stated_payment(raw), lifecycle="credited", date_key="creditDate")
  return {**dto, **stated(creditedInvoiceRef=_credited_invoice(raw))}


def map_bokio_to_customer(raw: Raw) -> Dto:
  """mapBokioToCustomer. `type` is company or private."""
  contacts = nullish(raw.get("contactsDetails"), [])
  contact = next((contact for contact in contacts if contact.get("isDefault") is True), contacts[0] if contacts else None)
  party = _party(nullish(raw.get("name"), ""), raw.get("orgNumber"), raw.get("address"))
  terms = None if raw.get("paymentTerms") is None else from_double(to_number(raw["paymentTerms"]))
  id_ = js_str(nullish(raw.get("id"), ""))
  return {
    "id": id_,
    "customerNumber": id_,
    "type": "private" if raw.get("type") == "private" else "company",
    "party": party | stated(contact=None if contact is None else pick(contact, {"email": "email", "telephone": "phone", "name": "name"})),
    "active": True,
    **pick(raw, {"vatNumber": "vatNumber"}),
    **stated(defaultPaymentTermsDays=None if terms is None or terms.is_nan() else terms),
    "_raw": raw,
  }


def map_bokio_to_journal(raw: Raw) -> Dto:
  """mapBokioToJournal."""
  return {
    "id": js_str(nullish(raw.get("id"), "")),
    "journalNumber": js_str(nullish(raw.get("journalEntryNumber"), raw.get("number"), raw.get("id"), "")),
    **pick(raw, {"description": "title", "createdAt": "createdAt"}),
    "registrationDate": nullish(raw.get("date"), ""),
    "entries": [
      {
        "accountNumber": js_str(nullish(item.get("account"), item.get("accountNumber"), "")),
        "debit": decimal(item.get("debit")),
        "credit": decimal(item.get("credit")),
        **pick(item, {"description": "description"}),
      }
      for item in nullish(raw.get("items"), [])
    ],
    "_raw": raw,
  }


def map_bokio_to_accounting_account(raw: Raw) -> Dto:
  """mapBokioToAccountingAccount. Bokio's `accountType` is only ever 'basePlanAccount', so the BAS number gives the type."""
  number = nullish(raw.get("account"), raw.get("accountNumber"), raw.get("number"))
  balance = raw.get("accountBalance")
  return {
    "accountNumber": js_str(nullish(number, "")),
    "name": nullish(raw.get("name"), ""),
    **stated(type=bas_account_type(to_number(number)), balanceCarriedForward=None if balance is None else from_double(to_number(balance))),
    "active": raw.get("isActive") is not False,
    "_raw": raw,
  }


_PAYMENT_DETAILS: Final = {
  "bankgiro": {"bankGiro": "bankgiroNumber"},
  "plusgiro": {"plusGiro": "plusgiroNumber"},
  "transfer": {"clearingNumber": "clearingNumber", "bankAccount": "accountNumber"},
  "internationalPayment": {"iban": "iban", "bic": "bic"},
}
"""The one way a Bokio supplier is paid: the giro or account each `paymentDetails.type` names."""


def _text(value: Any) -> str | None:
  return js_trim(value) or None if isinstance(value, str) else None


def map_bokio_to_supplier(raw: Raw) -> Dto:
  """mapBokioToSupplier. A Bokio supplier has no contacts and no payment terms."""
  details = raw.get("paymentDetails") or {}
  id_ = js_str(nullish(raw.get("id"), ""))
  return {
    "id": id_,
    "supplierNumber": id_,
    "party": _party(nullish(raw.get("name"), ""), raw.get("orgNumber"), raw.get("address")),
    "active": True,
    **pick(raw, {"vatNumber": "vatNumber"}),
    **stated(
      **{field: _text(details.get(key)) for field, key in _PAYMENT_DETAILS.get(js_str(details.get("type")), {}).items()},
      currencyCode=_text(raw.get("currency")),
    ),
    "_raw": raw,
  }


def map_bokio_to_supplier_invoice(raw: Raw) -> Dto:
  """mapBokioToSupplierInvoice (`supplierInvoiceGet`). The schema has no status, no paidAmount and no totalTax; those are
  the sales invoice's, and reading them here left every migrated invoice open in full.

  `remainingAmount`, the open balance, is the one payment signal. Absent, the whole total is outstanding; a 0 kr record is
  amount-less, not settled. A supplier kreditfaktura arrives with a negative total and no credited invoice, so it lands
  unpaired."""
  currency = nullish(raw.get("currency"), "SEK")
  total = decimal(raw.get("totalAmount"))
  remaining = read_number(raw, ["remainingAmount"])
  paid = remaining is not None and total > 0 and remaining <= 0
  document = document_state(issued=True, cancelled=False, credit_flag=False, total=total)
  booked = "booked" if (raw.get("journalEntryRef") or {}).get("id") else "sent"
  return {
    "id": js_str(nullish(raw.get("id"), "")),
    "invoiceNumber": stated_document_number(raw.get("invoiceNumber")),
    "issueDate": nullish(raw.get("invoiceDate"), ""),
    **pick(raw, {"dueDate": "dueDate", "ocrNumber": "ocrNumber"}),
    **stated(invoiceTypeCode=document.invoice_type_code),
    "currencyCode": currency,
    "status": document.status or ("paid" if paid else booked),
    "supplier": _party(nullish((raw.get("supplierRef") or {}).get("name"), "")),
    "buyer": _party(""),
    "lines": [_line(line, position, currency) for position, line in enumerate(nullish(raw.get("lineItems"), []), 1)],
    **document_totals(total, resolve_vat_triple(gross=total, vat=read_number(raw, _VAT_KEYS)), currency),
    "paymentStatus": {"paid": paid, "balance": amount(total if remaining is None else remaining, currency), "source": "balance"},
    "_raw": raw,
  }


def map_bokio_to_company_information(raw: Raw) -> Dto:
  """mapBokioToCompanyInformation."""
  name = nullish(raw.get("name"), "")
  address = raw.get("address")
  return {
    "companyName": name,
    **pick(raw, {"organizationNumber": "organizationNumber", "vatNumber": "vatNumber", "baseCurrency": "currency"}),
    "legalEntity": {"registrationName": name, **pick(raw, {"companyId": "organizationNumber"}), "companyIdSchemeId": "SE:ORGNR"},
    **stated(address=pick(address, _ADDRESS) if isinstance(address, dict) else None),
    "_raw": raw,
  }
