"""What every provider mapper builds its DTOs with (src/lib/providers/dto.ts and types.ts).

A DTO is a dict under its TS keys. A field the payload does not carry is left out, where the TS held undefined; a null is
kept."""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from api.common.js_json import js_to_number
from api.money import Number, from_double, to_double

type Raw = Mapping[str, Any]
type Dto = dict[str, Any]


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


def stated(**fields: Any) -> Dto:
  """The fields that have a value: the TS wrote undefined for the others."""
  return {field: value for field, value in fields.items() if value is not None}
