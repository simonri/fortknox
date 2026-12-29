"""Supplier register files (Excel or CSV) as rows (port of src/lib/import/suppliers/parser.ts)."""

from collections.abc import Mapping
from typing import Any, Final, cast, get_args

from api.common.js_error import truthy
from api.common.js_regex import js_re
from api.common.shared_types import CURRENCIES, SupplierType
from api.common.zod import js_trim
from api.sie.shared.classify import classify_supplier
from api.sie.shared.column_checks import ColumnShapeCheck, column_name, unmap_columns_the_data_contradicts
from api.sie.shared.column_utils import cell_or_null, parse_payment_terms
from api.sie.shared.stated_fields import ANY_BUSINESS_WORDS, says_only_company, stated_type
from api.sie.shared.workbook_reader import read_best_sheet
from api.sie.suppliers.column_detector import detect_supplier_columns
from api.sie.suppliers.types import DetectedSupplierColumns, ParsedSupplierRow, ParsedSuppliersFile
from api.vat.country_codes import normalize_country_code

_TOO_FEW_ROWS = "Filen innehåller för få rader."
_NO_SUPPLIERS = "Inga giltiga leverantörsrader hittades. Kontrollera att namnkolumnen är korrekt mappad."

_EMAIL: Final = js_re(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_ORG_NUMBER: Final = js_re(r"^[\d\s\-]{6,20}$")
_IBAN: Final = js_re(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
_SPACES: Final = js_re(r"\s")
_SPACES_AND_DOTS: Final = js_re(r"[\s.]")

_TYPE_WORDS: dict[str, SupplierType] = {
  **dict.fromkeys(("swedish", "svensk", "ab", "aktiebolag", *ANY_BUSINESS_WORDS), "swedish_business"),
  "eu": "eu_business",
  **dict.fromkeys(("non-eu", "utomeu", "utländsk", "utlandsk"), "non_eu_business"),
  **{name: name for name in get_args(SupplierType.__value__)},
}

_NO_COLUMNS: DetectedSupplierColumns = {
  "name_col": 0,
  "org_number_col": None,
  "supplier_type_col": None,
  "email_col": None,
  "phone_col": None,
  "address_line1_col": None,
  "address_line2_col": None,
  "postal_code_col": None,
  "city_col": None,
  "country_col": None,
  "vat_number_col": None,
  "bankgiro_col": None,
  "plusgiro_col": None,
  "bank_account_col": None,
  "iban_col": None,
  "bic_col": None,
  "payment_terms_col": None,
  "default_currency_col": None,
  "notes_col": None,
  "confidence": 0,
}


def _is_email(value: str) -> bool:
  return _EMAIL.search(value) is not None


def _is_org_number_shaped(value: str) -> bool:
  return _ORG_NUMBER.search(value) is not None


def _is_iban(value: str) -> bool:
  return _IBAN.search(value) is not None


def _compact(value: str) -> str:
  return _SPACES.sub("", value).upper()


# The detected columns the file's own data can overrule.
_SHAPE_CHECKS = (
  ColumnShapeCheck("email_col", "E-post", _is_email),
  ColumnShapeCheck("org_number_col", "Org-/personnummer", _is_org_number_shaped),
  ColumnShapeCheck("country_col", "Land", lambda value: normalize_country_code(value) is not None),
  ColumnShapeCheck("iban_col", "IBAN", lambda value: _is_iban(_compact(value))),
)


def _known_currency(value: str | None) -> str | None:
  """The code of a currency the register knows."""
  code = js_trim(value).upper() if value else None
  return code if code in CURRENCIES else None


def _giro_number(value: str | None) -> str | None:
  return _SPACES_AND_DOTS.sub("", value) or None if value else None


def parse_suppliers_file(data: bytes, filename: str, column_overrides: Mapping[str, Any] | None = None) -> ParsedSuppliersFile:
  """parseSuppliersFile: a row per supplier, each with what is wrong with it. `column_overrides` is the user's mapping."""
  best = read_best_sheet(data, filename)
  # An empty mapping is still the user's: only a missing one leaves the columns to detection.
  overrides = cast("DetectedSupplierColumns", column_overrides) if truthy(column_overrides) else None
  if len(best.rows) < 2:
    return {
      "filename": filename,
      "sheet_name": best.sheet_name,
      "total_rows": 0,
      "detected_columns": _NO_COLUMNS if overrides is None else overrides,
      "headers": best.rows[0] if best.rows else [],
      "preview_rows": [],
      "rows": [],
      "warnings": [_TOO_FEW_ROWS],
    }

  headers, data_rows = best.rows[0], best.rows[1:]
  warnings: list[str] = []
  if overrides is not None:
    columns = overrides
  else:
    columns, warnings = unmap_columns_the_data_contradicts(detect_supplier_columns(headers), headers, data_rows, _SHAPE_CHECKS)

  def header(key: str) -> str:
    index = columns.get(key)
    return "" if index is None else column_name(headers, index)

  # Without a name column the first one is read, so the mapping step the low confidence opens has rows to show.
  # A mapping that leaves the key out does the same; one that sends null reads no name, so no rows (`null >= 0` in JS).
  picked = columns.get("name_col", 0)
  name_col = None if picked is None else max(picked, 0)

  rows: list[ParsedSupplierRow] = []
  for i, row in enumerate(data_rows):

    def cell(key: str, row: list[str] = row) -> str | None:
      index = columns.get(key)
      return cell_or_null(row[index]) if index is not None and 0 <= index < len(row) else None

    name = cell_or_null(row[name_col]) if name_col is not None and name_col < len(row) else None
    if not name:
      continue
    org_number, email, country_raw, vat_number = cell("org_number_col"), cell("email_col"), cell("country_col"), cell("vat_number_col")
    iban, bic = cell("iban_col"), cell("bic_col")
    iban = _compact(iban) if iban else None
    currency = _known_currency(cell("default_currency_col"))
    # A name that is no country is kept as typed, so the preview can show it on the flagged row.
    country_code = normalize_country_code(country_raw) if country_raw else "SE"
    type_raw = cell("supplier_type_col")
    explicit_type = _TYPE_WORDS.get(js_trim(type_raw.lower())) if type_raw else None

    # Each error names the column and the value, so a wrong column reads as one.
    errors: list[str] = []
    if email and not _is_email(email):
      errors.append(f'Ogiltig e-postadress "{email}" i kolumnen "{header("email_col")}"')
    if country_raw and not country_code:
      errors.append(f'Okänt land "{js_trim(country_raw)}" i kolumnen "{header("country_col")}" (ange landskod, t.ex. SE eller DE)')
    if org_number and not _is_org_number_shaped(org_number):
      errors.append(f'Ogiltigt org-/personnummer "{org_number}" i kolumnen "{header("org_number_col")}"')
    if iban and not _is_iban(iban):
      errors.append(f'Ogiltigt IBAN "{iban}" i kolumnen "{header("iban_col")}"')

    rows.append(
      {
        "row_index": i + 2,
        "name": name,
        "supplier_type": explicit_type or classify_supplier(org_number=org_number, vat_number=vat_number, country=country_raw),
        "supplier_type_stated": stated_type(only_company=says_only_company(type_raw), names_type=explicit_type is not None),
        "country_stated": country_raw is not None,
        "default_currency_stated": currency is not None,
        "org_number": org_number,
        "email": email,
        "phone": cell("phone_col"),
        "address_line1": cell("address_line1_col"),
        "address_line2": cell("address_line2_col"),
        "postal_code": cell("postal_code_col"),
        "city": cell("city_col"),
        "country": country_code or js_trim(country_raw or ""),
        "vat_number": vat_number,
        "bankgiro": _giro_number(cell("bankgiro_col")),
        "plusgiro": _giro_number(cell("plusgiro_col")),
        "bank_account": cell("bank_account_col"),
        "iban": iban,
        "bic": _compact(bic) if bic else None,
        "default_payment_terms": parse_payment_terms(cell("payment_terms_col")),
        "default_currency": currency or "SEK",
        "notes": cell("notes_col"),
        "is_valid": not errors,
        "validation_errors": errors,
      }
    )

  if not rows:
    warnings.append(_NO_SUPPLIERS)
  return {
    "filename": filename,
    "sheet_name": best.sheet_name,
    "total_rows": len(rows),
    "detected_columns": columns,
    "headers": headers,
    "preview_rows": data_rows[:5],
    "rows": rows,
    "warnings": warnings,
  }
