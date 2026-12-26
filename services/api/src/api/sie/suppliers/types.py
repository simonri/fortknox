"""The supplier register import's shapes (port of src/lib/import/suppliers/types.ts). Rows are the JSON objects the review
step gets and sends back."""

from typing import TypedDict

from api.common.shared_types import SupplierType
from api.sie.shared.stated_fields import TypeStated


class DetectedSupplierColumns(TypedDict):
  name_col: int
  org_number_col: int | None
  supplier_type_col: int | None
  email_col: int | None
  phone_col: int | None
  address_line1_col: int | None
  address_line2_col: int | None
  postal_code_col: int | None
  city_col: int | None
  country_col: int | None
  vat_number_col: int | None
  bankgiro_col: int | None
  plusgiro_col: int | None
  bank_account_col: int | None
  iban_col: int | None
  bic_col: int | None
  payment_terms_col: int | None
  default_currency_col: int | None
  notes_col: int | None
  confidence: float


class ParsedSupplierRow(TypedDict):
  row_index: int
  name: str
  # Read from the file, or filled in for a new supplier when it gives none (the type from the rest of the row, SE, SEK):
  # what the row itself says is in the three `_stated` fields, and an update writes only that.
  supplier_type: SupplierType
  supplier_type_stated: TypeStated
  country_stated: bool
  default_currency_stated: bool
  org_number: str | None
  email: str | None
  phone: str | None
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  country: str
  vat_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  bank_account: str | None
  iban: str | None
  bic: str | None
  default_payment_terms: int | None
  default_currency: str
  notes: str | None
  is_valid: bool
  validation_errors: list[str]


class ParsedSuppliersFile(TypedDict):
  filename: str
  sheet_name: str
  total_rows: int
  detected_columns: DetectedSupplierColumns
  headers: list[str]
  preview_rows: list[list[str]]
  rows: list[ParsedSupplierRow]
  warnings: list[str]


class SupplierImportError(TypedDict):
  row_index: int
  name: str
  reason: str
