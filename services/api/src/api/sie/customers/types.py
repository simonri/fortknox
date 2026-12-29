"""The customer register import's shapes (port of src/lib/import/customers/types.ts). Rows are the JSON objects the review
step gets and sends back."""

from typing import TypedDict

from api.sie.shared.classify import ImportedCustomerType
from api.sie.shared.stated_fields import TypeStated


class DetectedCustomerColumns(TypedDict):
  name_col: int
  customer_number_col: int | None
  org_number_col: int | None
  customer_type_col: int | None
  email_col: int | None
  phone_col: int | None
  address_line1_col: int | None
  address_line2_col: int | None
  postal_code_col: int | None
  city_col: int | None
  country_col: int | None
  vat_number_col: int | None
  payment_terms_col: int | None
  notes_col: int | None
  confidence: float


class ParsedCustomerRow(TypedDict):
  row_index: int
  name: str
  # Read from the file, or filled in for a new customer when it gives none: what the row itself says is
  # customer_type_stated and country_stated, and an update writes only that.
  customer_type: ImportedCustomerType
  customer_type_stated: TypeStated
  country_stated: bool
  customer_number: str | None
  org_number: str | None
  email: str | None
  phone: str | None
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  country: str
  vat_number: str | None
  default_payment_terms: int | None
  notes: str | None
  is_valid: bool
  validation_errors: list[str]


class ParsedCustomersFile(TypedDict):
  filename: str
  sheet_name: str
  total_rows: int
  detected_columns: DetectedCustomerColumns
  headers: list[str]
  preview_rows: list[list[str]]
  rows: list[ParsedCustomerRow]
  warnings: list[str]


class CustomerImportError(TypedDict):
  row_index: int
  name: str
  reason: str
