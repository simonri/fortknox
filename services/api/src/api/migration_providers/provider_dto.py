"""What every provider mapper builds its DTOs with (src/lib/providers/dto.ts and types.ts).

A DTO is a dict under its TS keys. A field the payload does not carry is left out, where the TS held undefined; a null is
kept. Amounts keep the sign the provider states them with; the importer resolves the convention once. Every sales and
supplier mapper sets `invoiceTypeCode` for a credit note through document_state: it is the one signal the importer reads
(tests/import_export/test_credit_note_contract.py)."""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final, Literal

from api.common.js_error import js_str, js_trim
from api.common.js_json import js_to_number
from api.migration_providers.amounts import ResolvedVat
from api.money import Number, from_double, to_double

type Raw = Mapping[str, Any]
type Dto = dict[str, Any]
type InvoiceStatusCode = Literal["draft", "sent", "booked", "paid", "overdue", "cancelled", "credited"]

CREDIT_NOTE_TYPE_CODE: Final = "381"
"""UNCL1001 document type of a kreditfaktura: the value `invoiceTypeCode` is read for."""


class ResourceType(StrEnum):
  SALES_INVOICES = "salesinvoices"
  SUPPLIER_INVOICES = "supplierinvoices"
  CUSTOMERS = "customers"
  SUPPLIERS = "suppliers"
  JOURNALS = "journals"
  ACCOUNTING_ACCOUNTS = "accountingaccounts"
  COMPANY_INFORMATION = "companyinformation"
  CREDIT_NOTES = "creditnotes"
  """Kreditfakturor the provider keeps on a resource of their own (Bokio's /credit-notes); their mapper still yields a
  SalesInvoiceDto with invoiceTypeCode 381."""
  ACCOUNTING_PERIODS = "accountingperiods"
  FINANCIAL_DIMENSIONS = "financialdimensions"
  BALANCE_SHEET = "balancesheet"
  INCOME_STATEMENT = "incomestatement"
  TRIAL_BALANCES = "trialbalances"
  PAYMENTS = "payments"
  ATTACHMENTS = "attachments"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceConfig:
  """Where a provider serves a resource, and what turns its rows into DTOs."""

  list_endpoint: str
  detail_endpoint: str
  id_field: str
  mapper: Callable[[Raw], Dto]
  singleton: bool = False


def nullish(*values: Any) -> Any:
  """`a ?? b ?? c`."""
  return next((value for value in values if value is not None), None)


def nested(raw: Raw, key: str) -> Raw:
  """`raw[key]?.[...]`: the object a payload nests under a key, empty for anything else, whose fields the TS read as
  undefined."""
  value = raw.get(key)
  return value if isinstance(value, dict) else {}


def non_empty_string(value: Any) -> str | None:
  """nonEmptyString: a text trimmed; None when it is blank or no text."""
  return (js_trim(value) or None) if isinstance(value, str) else None


def to_number(value: Any) -> float:
  """`Number(value)` for a JSON number, string, boolean or null."""
  if value is None:
    return 0.0
  if isinstance(value, str):
    return js_to_number(value)
  return float(value) if isinstance(value, int | float | Decimal) else math.nan


def decimal(value: Number | None) -> Decimal:
  """`(value as number) ?? 0`."""
  return Decimal(0) if value is None else from_double(to_double(value))


def subtract(a: Decimal, b: Decimal) -> Decimal:
  """`a - b` as the TS's doubles gave it."""
  return from_double(to_double(a) - to_double(b))


def amount(value: Decimal, currency: str) -> Dto:
  return {"value": value, "currencyCode": currency}


def pick(raw: Raw, fields: Mapping[str, str]) -> Dto:
  """The DTO fields copied as they stand, each named beside the payload key it comes from."""
  return {field: raw[key] for field, key in fields.items() if key in raw}


def pick_first(raw: Raw, field: str, *keys: str) -> Dto:
  """`{ [field]: raw[a] ?? raw[b] }`: left out when nothing is stated, null when the last key says so."""
  value = nullish(*(raw.get(key) for key in keys))
  return pick(raw, {field: keys[-1]}) if value is None else {field: value}


def stated(**fields: Any) -> Dto:
  """The fields that have a value: the TS wrote undefined for the others."""
  return {field: value for field, value in fields.items() if value is not None}


def stated_document_number(value: Any) -> str:
  """statedDocumentNumber: the number a provider states for a document, trimmed; "" when it states none."""
  return "" if value is None else js_trim(js_str(value))


def sales_document_number(number: Any, record_id: Any, status: InvoiceStatusCode) -> str:
  """salesDocumentNumber: a provider numbers a document when it is issued, and its record id is not an invoice number, so
  a draft or cancelled document without one gets "" (NULL at the insert). An issued document needs a number to be
  stored at all, so it keeps the record id."""
  document_number = stated_document_number(number)
  if document_number or status in ("draft", "cancelled"):
    return document_number
  return js_str(nullish(record_id, ""))


def company_party(name: Any, org_number: Any = None) -> Dto:
  """A party under its organisationsnummer, when it states one."""
  if not org_number:
    return {"name": name, "identifications": []}
  return {
    "name": name,
    "identifications": [{"id": org_number, "schemeId": "SE:ORGNR"}],
    "legalEntity": {"registrationName": name, "companyId": org_number, "companyIdSchemeId": "SE:ORGNR"},
  }


def document_totals(total: Decimal, vat: ResolvedVat, currency: str) -> Dto:
  """A document's header totals; a net or VAT the payload did not establish is left out, never the gross or zero."""
  return {
    **stated(taxTotal=None if vat.vat is None else {"taxAmount": amount(vat.vat, currency)}),
    "legalMonetaryTotal": {
      **stated(lineExtensionAmount=None if vat.net is None else amount(vat.net, currency)),
      "taxInclusiveAmount": amount(total, currency),
      "payableAmount": amount(total, currency),
    },
  }


def bas_account_type(number: float) -> str | None:
  """The account type of a BAS number, by its class."""
  if 1000 <= number < 2000:
    return "asset"
  if 2000 <= number < 3000:
    return "liability"
  if 3000 <= number < 4000:
    return "revenue"
  return "expense" if 4000 <= number < 9000 else None
