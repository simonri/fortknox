"""WINT documents as the migration's DTOs (port of src/lib/providers/wint/mapper.ts; the company's is
company_information's). Field names follow WINT's v1 swagger. Account numbers arrive as integers and leave as strings."""

from decimal import Decimal
from typing import Any, Final

from api.common.js_error import js_str
from api.migration_providers import provider_dto
from api.migration_providers.amounts import multiply_if_both_present, read_number, resolve_vat_triple
from api.migration_providers.document_state import DocumentState, StatedPayment, document_payment, document_state
from api.migration_providers.provider_dto import (
  Dto,
  Raw,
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
  to_number,
)
from api.money import from_double, round_ore

_PAYMENT_STATES: Final = ("Paid", "PartiallyPaid", "PartiallyPaidOverdue")
"""PaymentState values that say money moved on the invoice."""

_ADDRESS: Final = {"streetName": "Street1", "additionalStreetName": "Street2", "cityName": "City", "postalZone": "ZipCode", "countryCode": "CountryCode"}


def _amount(value: Decimal, currency: str) -> Dto:
  return provider_dto.amount(round_ore(value), currency)


def _date_only(value: Any) -> str | None:
  """dateOnly: WINT's date-times are ISO with a time part."""
  return (value[:10] or None) if isinstance(value, str) else None


def _address(value: Any) -> Dto | None:
  return pick(value, _ADDRESS) if isinstance(value, dict) else None


def _is_paid(raw: Raw) -> bool:
  """isWintInvoicePaid: WINT says so, from either enum. LeftToPay corroborates, but a missing one never reads as paid."""
  if raw.get("Status") == "Paid" or raw.get("PaymentState") == "Paid":
    return True
  total, left_to_pay = read_number(raw, ["TotalAmount"]), read_number(raw, ["LeftToPay"])
  return total is not None and total > 0 and left_to_pay is not None and left_to_pay <= 0


def _document_state(raw: Raw, total: Decimal) -> DocumentState:
  """wintDocumentState. `NotSent` says the document never went out, unless WINT says it was paid or credited since.
  `CreditStatus` describes the invoice that has been credited, so the negative total is the only credit note signal."""
  return document_state(
    issued=raw.get("Status") != "NotSent" or raw.get("CreditStatus") == "Credited",
    payment_stated=raw.get("PaymentState") in _PAYMENT_STATES,
    cancelled=raw.get("Status") == "Cancelled",
    credit_flag=False,
    total=total,
  )


def _invoice_status(raw: Raw, paid: bool) -> str:
  """deriveWintInvoiceStatus. Status: NotSent, Unpaid, OverdueReminderSent, OverdueReminderNotSent, Paid, Cancelled,
  Collection, ReminderFeeNotFullyPaid, Expires. PaymentState refines it: Unpaid, Paid, OverdueSoon, Overdue, PartiallyPaid,
  PartiallyPaidOverdue."""
  if raw.get("CreditStatus") == "Credited":
    return "credited"
  if paid:
    return "paid"
  overdue = raw.get("PaymentState") in ("Overdue", "PartiallyPaidOverdue")
  return "overdue" if overdue or raw.get("Status") in ("OverdueReminderSent", "OverdueReminderNotSent", "Collection") else "sent"


def _serial_number(raw: Raw) -> Decimal | None:
  """wintSerialNumber: nullable on the detail form, but a plain int64 on the list form, where a missing number arrives as
  0; neither is a löpnummer."""
  serial = read_number(raw, ["SerialNumber"])
  return serial if serial is not None and serial > 0 else None


def _line(row: Raw, position: int, currency: str) -> Dto:
  quantity, unit_price = read_number(row, ["Quantity"]), read_number(row, ["OverriddenUnitPrice", "UnitPrice"])
  article = row.get("ArticleId")
  return {
    "id": js_str(nullish(row.get("Id"), position)),
    **pick_first(row, "description", "OverriddenDescription", "Description"),
    **pick(nested(row, "Unit"), {"unitCode": "Text"}),
    **stated(
      quantity=quantity,
      unitPrice=None if unit_price is None else _amount(unit_price, currency),
      taxPercent=read_number(row, ["OverriddenVat", "Vat"]),
      articleNumber=None if article is None else js_str(article),
    ),
    "lineExtensionAmount": _amount(decimal(multiply_if_both_present(quantity, unit_price)), currency),
    **pick(row, {"itemName": "Description"}),
  }


def map_wint_to_sales_invoice(raw: Raw) -> Dto:
  """mapWintToSalesInvoice. An invoice without a number gets none unless it was issued. WINT states no invoice date:
  PostingDate is the day it was issued."""
  currency = raw.get("Currency") or "SEK"
  total, tax = decimal(read_number(raw, ["TotalAmount"])), read_number(raw, ["TotalTax"])
  document = _document_state(raw, total)
  stated_paid = _is_paid(raw)
  balance = Decimal(0) if stated_paid else nullish(read_number(raw, ["LeftToPay"]), total)
  payment = document_payment(document, total, StatedPayment(stated_paid, balance))
  status = document.status or _invoice_status(raw, payment.paid)
  vat = resolve_vat_triple(gross=total, vat=tax)
  terms = raw.get("PaymentTerms")
  return {
    "id": js_str(nullish(raw.get("Id"), "")),
    "invoiceNumber": sales_document_number(_serial_number(raw), raw.get("Id"), status),
    "issueDate": _date_only(raw.get("PostingDate")) or "",
    **stated(
      dueDate=_date_only(raw.get("DueDate")),
      deliveryDate=_date_only(raw.get("DeliveryDate")),
      invoiceTypeCode=document.invoice_type_code,
      paymentTerms=None if terms is None else f"{js_str(terms)} dagar",
    ),
    "currencyCode": currency,
    "status": status,
    "supplier": company_party(""),
    "customer": company_party(nullish(raw.get("CustomerName"), ""), raw.get("CustomerOrgNo")),
    "lines": [_line(row, position, currency) for position, row in enumerate(nullish(raw.get("Rows"), []), 1)],
    **document_totals(round_ore(total), vat if vat.vat is None else vat._replace(vat=round_ore(vat.vat)), currency),
    "paymentStatus": {
      "paid": payment.paid,
      "balance": _amount(payment.balance, currency),
      **stated(lastPaymentDate=_date_only(raw.get("PaymentDate"))),
    },
    **pick(raw, {"note": "Notes", "buyerReference": "CustomerReference", "updatedAt": "LastUpdated"}),
    "_raw": raw,
  }


def map_wint_to_customer(raw: Raw) -> Dto:
  """mapWintToCustomer. WINT has no customer number: the Id is what its own invoices reference."""
  record_id = js_str(nullish(raw.get("Id"), ""))
  contact = stated(email=raw.get("EmailAddress") or None, telephone=raw.get("PhoneNumber") or None)
  delivery_address = _address(raw.get("DeliveryAddress"))
  return {
    "id": record_id,
    "customerNumber": record_id,
    "type": "private" if raw.get("Type") == "PrivatePerson" else "company",
    "party": {
      **company_party(nullish(raw.get("Name"), ""), raw.get("OrgNumber")),
      **stated(postalAddress=_address(raw.get("BillingAddress")), contact=contact or None),
    },
    **stated(
      deliveryAddresses=None if delivery_address is None else [delivery_address],
      vatNumber=raw.get("VatNumber") or None,
      defaultPaymentTermsDays=read_number(raw, ["PaymentTerms"]),
    ),
    "active": raw.get("Inactive") is not True,
    **pick(raw, {"updatedAt": "LastUpdated"}),
    "_raw": raw,
  }


def _account_type(number: Decimal) -> str | None:
  """The BAS class, but 20xx is eget kapital, not a liability, and 83xx financial income, not an expense."""
  if 2000 <= number < 2100:
    return "equity"
  return "revenue" if 8300 <= number < 8400 else bas_account_type(float(number))


def map_wint_to_accounting_account(raw: Raw) -> Dto:
  """mapWintToAccountingAccount."""
  number, opening, sru = read_number(raw, ["Number"]), raw.get("Ib"), raw.get("SRU")
  return {
    "accountNumber": js_str(nullish(raw.get("Number"), "")),
    "name": nullish(raw.get("Name"), ""),
    **stated(
      type=None if number is None else _account_type(number),
      balanceBroughtForward=None if opening is None else round_ore(from_double(to_number(opening))),
      sruCode=None if sru is None else js_str(sru),
    ),
    "active": True,
    "_raw": raw,
  }
