"""Björn Lundén documents as the migration's DTOs (port of src/lib/providers/bjornlunden/mapper.ts)."""

import math
from decimal import Decimal
from typing import Any, Final

from api.common.js_error import js_str
from api.migration_providers.amounts import read_number, resolve_vat_triple
from api.migration_providers.document_state import DocumentState, StatedPayment, document_payment, document_state
from api.migration_providers.provider_dto import Dto, Raw, amount, decimal, nullish, pick, stated, subtract, to_number
from api.money import from_double, to_double

_VAT_KEYS: Final = ("vatAmountInLocalCurrency", "vatAmount", "vat", "totalVat")
"""BL's invoice list carries only the gross and no line items, and is not documented to carry a VAT total; these are the
spellings its endpoints use elsewhere. When none matches, the VAT stays unknown and the migration reports it, instead of
the mapper asserting zero: reporting the gross as the net made every BL invoice a 0 kr VAT sale."""


def _status_codes(raw: Raw) -> list[float]:
  """BL's `status`, an array of numeric codes: 0 unpaid, 1 overdue, 2 fully paid, 3 partially paid, 4 overpaid,
  5 deleted, 6 customer loss, 7 marked for collection, 8 sent for collection. Codes from 40 are ROT/RUT, factoring and
  e-invoice transport noise, ignored here."""
  status = raw.get("status")
  return [code for code in map(to_number, status) if math.isfinite(code)] if isinstance(status, list) else []


def _status_text(raw: Raw) -> str | None:
  """A plain string is handled defensively, should BL ever send one."""
  status = raw.get("status")
  return status.lower() if isinstance(status, str) else None


def _is_paid(raw: Raw) -> bool:
  """The `paid` flag or a status code saying so, the one reading of BL's two signals."""
  codes = _status_codes(raw)
  return raw.get("paid") is True or 2 in codes or 4 in codes


def _document_state(raw: Raw, total: Decimal) -> DocumentState:
  """A deleted (makulerad) or written-off (kundförlust) invoice is voided, and a `preliminary` one was never issued. No
  field flags a credit invoice; it arrives with a negative amount."""
  codes = _status_codes(raw)
  return document_state(
    issued=raw.get("preliminary") is not True,
    payment_stated=_is_paid(raw) or 3 in codes,
    cancelled=5 in codes or 6 in codes or _status_text(raw) == "cancelled",
    credit_flag=False,
    total=total,
  )


def _invoice_status(raw: Raw, paid: bool) -> str:
  """The lifecycle of an issued, ordinary invoice; the codes refine what the flags can't express."""
  if paid:
    return "paid"
  codes = _status_codes(raw)
  if 1 in codes or 7 in codes or 8 in codes:
    return "overdue"
  text = _status_text(raw)
  return text if text in ("credited", "sent") else "booked"


def _invoice(raw: Raw, total: Decimal, remaining: Decimal, parties: Dto) -> Dto:
  """What the two registers' invoices share. The list responses carry no line items."""
  currency = nullish(raw.get("currency"), "SEK")
  document = _document_state(raw, total)
  paid_in_full = _is_paid(raw)
  payment = document_payment(document, total, StatedPayment(paid=paid_in_full, balance=Decimal(0) if paid_in_full else remaining))
  vat = resolve_vat_triple(gross=total, vat=read_number(raw, _VAT_KEYS))
  return {
    "id": js_str(nullish(raw.get("entityId"), raw.get("invoiceNumber"), "")),
    "invoiceNumber": js_str(nullish(raw.get("invoiceNumber"), "")),
    "issueDate": nullish(raw.get("invoiceDate"), ""),
    **pick(raw, {"dueDate": "dueDate"}),
    **stated(invoiceTypeCode=document.invoice_type_code),
    "currencyCode": currency,
    "status": document.status or _invoice_status(raw, payment.paid),
    **parties,
    "lines": [],
    **stated(taxTotal=None if vat.vat is None else {"taxAmount": amount(vat.vat, currency)}),
    "legalMonetaryTotal": {
      **stated(lineExtensionAmount=None if vat.net is None else amount(vat.net, currency)),
      "taxInclusiveAmount": amount(total, currency),
      "payableAmount": amount(total, currency),
    },
    "paymentStatus": {"paid": payment.paid, "balance": amount(payment.balance, currency)},
    "_raw": raw,
  }


def _invoice_party(name: Any, id_: Any, scheme_id: str) -> Dto:
  return {"name": nullish(name, ""), "identifications": [{"id": js_str(id_), "schemeId": scheme_id}] if id_ else []}


_NO_PARTY: Final[Dto] = {"name": "", "identifications": []}


def map_bl_to_sales_invoice(raw: Raw) -> Dto:
  """mapBLToSalesInvoice."""
  total = decimal(nullish(raw.get("amountInLocalCurrency"), raw.get("amount")))
  customer = _invoice_party(raw.get("customerName"), raw.get("customerId"), "BL:CUSTOMER_ID")
  remaining = subtract(total, decimal(raw.get("amountPaidInLocalCurrency")))
  return _invoice(raw, total, remaining, {"supplier": {**_NO_PARTY}, "customer": customer})


def map_bl_to_supplier_invoice(raw: Raw) -> Dto:
  """mapBLToSupplierInvoice. BL names no credited invoice, so a credit note lands unpaired."""
  total = decimal(raw.get("amountInLocalCurrency"))
  stated_remaining = raw.get("amountRemainingInLocalCurrency")
  remaining = subtract(total, decimal(raw.get("amountPaidInLocalCurrency"))) if stated_remaining is None else decimal(stated_remaining)
  supplier = _invoice_party(raw.get("supplierName"), raw.get("supplierId"), "BL:SUPPLIER_ID")
  return _invoice(raw, total, remaining, {"supplier": supplier, "buyer": {**_NO_PARTY}})


def _register_party(raw: Raw, org_number: Any, address: dict[str, str]) -> Dto:
  name = nullish(raw.get("name"), "")
  return {
    "name": name,
    "identifications": [{"id": org_number, "schemeId": "SE:ORGNR"}] if org_number else [],
    "postalAddress": pick(raw, address),
    **({"legalEntity": {"registrationName": name, "companyId": org_number, "companyIdSchemeId": "SE:ORGNR"}} if org_number else {}),
    "contact": pick(raw, {"telephone": "phone", "email": "email"}),
  }


def _register_entry(raw: Raw, number_field: str, party: Dto) -> Dto:
  terms = raw.get("paymentTerms")
  return {
    "id": js_str(nullish(raw.get("id"), raw.get("entityId"), "")),
    number_field: js_str(nullish(raw.get("id"), "")),
    "party": party,
    "active": raw.get("closed") is not True,
    **stated(defaultPaymentTermsDays=None if terms is None else from_double(to_number(terms))),
    "_raw": raw,
  }


def map_bl_to_customer(raw: Raw) -> Dto:
  """mapBLToCustomer."""
  address = {"streetName": "street", "additionalStreetName": "box", "postalZone": "zip", "cityName": "city", "countryCode": "country"}
  party = _register_party(raw, raw.get("organisationNumber"), address)
  return {**_register_entry(raw, "customerNumber", party), "type": "company", **pick(raw, {"vatNumber": "vatNumber"})}


def map_bl_to_supplier(raw: Raw) -> Dto:
  """mapBLToSupplier: the supplier register spells the same facts with other keys than the customer register."""
  address = {"streetName": "address1", "additionalStreetName": "address2", "postalZone": "zipCode", "cityName": "city", "countryCode": "countryCode"}
  party = _register_party(raw, raw.get("organisationId"), address)
  return {**_register_entry(raw, "supplierNumber", party), **pick(raw, {"vatNumber": "vatNr", "bankGiro": "bg", "plusGiro": "pg", "bankAccount": "iban"})}


def _ledger_entry(entry: Raw) -> Dto:
  """BL's ledger entry has a single `amount`: positive is debit, negative credit."""
  value = decimal(entry.get("amount"))
  return {
    "accountNumber": js_str(nullish(entry.get("accountId"), "")),
    "debit": value if value > 0 else Decimal(0),
    "credit": -value if value < 0 else Decimal(0),
    **pick(entry, {"description": "text"}),
  }


def map_bl_to_journal(raw: Raw) -> Dto:
  """mapBLToJournal."""
  entries = [_ledger_entry(entry) for entry in nullish(raw.get("ledgerEntries"), [])]
  total_debit = raw.get("totalDebitSum")
  if total_debit is None:
    total_debit = 0.0
    for entry in entries:
      total_debit += to_double(entry["debit"])
  year = raw.get("financialYearId")
  return {
    "id": js_str(nullish(raw.get("entityId"), raw.get("journalEntryId"), "")),
    "journalNumber": js_str(nullish(raw.get("journalId"), raw.get("journalEntryId"), "")),
    **pick(raw, {"description": "journalEntryText"}),
    "registrationDate": nullish(raw.get("journalEntryDate"), ""),
    **stated(fiscalYear=None if year is None else from_double(to_number(year))),
    "entries": entries,
    "totalDebit": amount(decimal(total_debit), "SEK"),
    "totalCredit": amount(decimal(raw.get("totalCreditSum")), "SEK"),
    "_raw": raw,
  }


_ACCOUNT_TYPES: Final = {"asset": "asset", "liability": "liability", "income": "revenue", "cost": "expense"}


def _account_type(raw: Raw) -> str | None:
  """BL's own `type`, which also covers off-plan accounts like 0099 "Konvertering"; the BAS number ranges when absent."""
  stated_type = _ACCOUNT_TYPES.get(js_str(nullish(raw.get("type"), "")).lower())
  if stated_type:
    return stated_type
  number = to_number(raw["id"]) if "id" in raw else math.nan
  if 1000 <= number < 2000:
    return "asset"
  if 2000 <= number < 3000:
    return "liability"
  if 3000 <= number < 4000:
    return "revenue"
  return "expense" if 4000 <= number < 9000 else None


def map_bl_to_accounting_account(raw: Raw) -> Dto:
  """mapBLToAccountingAccount."""
  sru_code, debit, credit = raw.get("sruCode"), raw.get("debit"), raw.get("credit")
  balance = None if debit is None and credit is None else from_double(to_number(debit) - to_number(credit))
  return {
    "accountNumber": js_str(nullish(raw.get("id"), "")),
    "name": nullish(raw.get("name"), ""),
    **stated(type=_account_type(raw), sruCode=None if sru_code is None else js_str(sru_code), balanceCarriedForward=balance),
    **pick(raw, {"vatCode": "vatCode"}),
    "active": raw.get("closed") is not True,
    "_raw": raw,
  }


def map_bl_to_company_information(raw: Raw) -> Dto:
  """mapBLToCompanyInformation."""
  name = nullish(raw.get("name"), "")
  return {
    "companyName": name,
    **pick(raw, {"organizationNumber": "orgNumber", "vatNumber": "vatNumber"}),
    "legalEntity": {"registrationName": name, **pick(raw, {"companyId": "orgNumber"}), "companyIdSchemeId": "SE:ORGNR"},
    "address": pick(raw, {"streetName": "street", "additionalStreetName": "box", "postalZone": "zip", "cityName": "city", "countryCode": "country"}),
    "contact": pick(raw, {"telephone": "phone", "email": "email"}),
    "baseCurrency": nullish((raw.get("preferredSettings") or {}).get("currency"), "SEK"),
    "_raw": raw,
  }
