"""Customer register files (Excel or CSV) as rows (port of src/lib/import/customers/parser.ts)."""

import re
from collections.abc import Mapping
from typing import Any, cast, get_args

from api.common.invariants.org_number import swedish_number_kind
from api.common.zod import js_trim
from api.customers.personal_number_shape import is_org_number_refused_on_individual
from api.sie.customers.column_detector import PRIVATE_PERSON_FLAG_KEYWORDS, detect_customer_columns
from api.sie.customers.types import DetectedCustomerColumns, ParsedCustomerRow, ParsedCustomersFile
from api.sie.shared.classify import ImportedBusinessType, ImportedCustomerType, classify_customer
from api.sie.shared.column_checks import ColumnShapeCheck, column_name, unmap_columns_the_data_contradicts
from api.sie.shared.column_utils import cell_or_null, matches_keywords, parse_payment_terms
from api.sie.shared.stated_fields import ANY_BUSINESS_WORDS, says_only_company, stated_type
from api.sie.shared.workbook_reader import read_best_sheet
from api.vat.country_codes import COUNTRY_CONSISTENCY_MESSAGES, check_country_consistency, default_country_for_party, normalize_country_code

_INDIVIDUAL_ORG_NUMBER_ERROR = "En privatperson har inget organisationsnummer: ange personnumret eller välj ett företag som kundtyp"
_TOO_FEW_ROWS = "Filen innehåller för få rader."
_NO_CUSTOMERS = "Inga giltiga kundrader hittades. Kontrollera att namnkolumnen är korrekt mappad."

_EMAIL = re.compile("[^\\s\ufeff@]+@[^\\s\ufeff@]+\\.[^\\s\ufeff@]+")
_ORG_NUMBER = re.compile("[0-9\\s\ufeff-]{6,20}")
_SWEDISH_NUMBER = re.compile(r"[0-9]{10}(?:[0-9]{2})?")
# The customer form's cap.
_CUSTOMER_NUMBER_MAX_LENGTH = 32

_TYPE_WORDS: dict[str, ImportedCustomerType] = {
  **dict.fromkeys(("privat", "privatperson", "person"), "individual"),
  **dict.fromkeys(("swedish", "ab", "aktiebolag", *ANY_BUSINESS_WORDS), "swedish_business"),
  "eu": "eu_business",
  **dict.fromkeys(("non-eu", "utomeu", "utländsk", "utlandsk"), "non_eu_business"),
  "individual": "individual",
  **{name: name for name in get_args(ImportedBusinessType.__value__)},
}
_YES = frozenset({"true", "sant", "ja", "yes", "1", "x"})
_NO = frozenset({"false", "falskt", "nej", "no", "0"})

_NO_COLUMNS: DetectedCustomerColumns = {
  "name_col": 0,
  "customer_number_col": None,
  "org_number_col": None,
  "customer_type_col": None,
  "email_col": None,
  "phone_col": None,
  "address_line1_col": None,
  "address_line2_col": None,
  "postal_code_col": None,
  "city_col": None,
  "country_col": None,
  "vat_number_col": None,
  "payment_terms_col": None,
  "notes_col": None,
  "confidence": 0,
}


def _is_email(value: str) -> bool:
  return _EMAIL.fullmatch(value) is not None


def _is_org_number_shaped(value: str) -> bool:
  return _ORG_NUMBER.fullmatch(value) is not None


# The detected columns the file's own data can overrule.
_SHAPE_CHECKS = (
  ColumnShapeCheck("email_col", "E-post", _is_email),
  ColumnShapeCheck("org_number_col", "Org-/personnummer", _is_org_number_shaped),
  ColumnShapeCheck("country_col", "Land", lambda value: normalize_country_code(value) is not None),
)


def _is_unreadable_swedish_number(customer_type: ImportedCustomerType, org_number: str) -> bool:
  """A Swedish company's number that is neither a company's nor a person's: a typo, or a VAT number in the wrong column."""
  digits = re.sub("[\\s\ufeff-]", "", org_number)
  return customer_type == "swedish_business" and _SWEDISH_NUMBER.fullmatch(digits) is not None and swedish_number_kind(org_number) == "none"


def _word(value: str) -> str:
  return js_trim(value.lower())


def _private_person_flag(value: str | None) -> bool | None:
  """parsePrivatePersonFlag: a yes/no cell, None when it is neither. SANT/FALSKT is how Swedish Excel saves True/False."""
  word = _word(value) if value else ""
  return True if word in _YES else False if word in _NO else None


def parse_customers_file(data: bytes, filename: str, column_overrides: Mapping[str, Any] | None = None) -> ParsedCustomersFile:
  """parseCustomersFile: a row per customer, each with what is wrong with it. `column_overrides` is the user's mapping."""
  best = read_best_sheet(data, filename)
  overrides = cast("DetectedCustomerColumns | None", column_overrides)
  if len(best.rows) < 2:
    return {
      "filename": filename,
      "sheet_name": best.sheet_name,
      "total_rows": 0,
      "detected_columns": overrides or _NO_COLUMNS,
      "headers": best.rows[0] if best.rows else [],
      "preview_rows": [],
      "rows": [],
      "warnings": [_TOO_FEW_ROWS],
    }

  headers, data_rows = best.rows[0], best.rows[1:]
  warnings: list[str] = []
  if overrides:
    columns = overrides
  else:
    columns, warnings = unmap_columns_the_data_contradicts(detect_customer_columns(headers), headers, data_rows, _SHAPE_CHECKS)

  def header(key: str) -> str:
    index = columns.get(key)
    return "" if index is None else column_name(headers, index)

  type_col = columns.get("customer_type_col")
  type_is_flag = type_col is not None and matches_keywords(headers[type_col] if type_col < len(headers) else "", PRIVATE_PERSON_FLAG_KEYWORDS)
  # Without a name column the first one is read, so the mapping step the low confidence opens has rows to show.
  name_col = max(columns["name_col"], 0)

  rows: list[ParsedCustomerRow] = []
  for i, row in enumerate(data_rows):

    def cell(key: str, row: list[str] = row) -> str | None:
      # A mapping from before a column existed has no key for it.
      index = columns.get(key)
      return cell_or_null(row[index]) if index is not None and 0 <= index < len(row) else None

    name = cell_or_null(row[name_col]) if name_col < len(row) else None
    if not name:
      continue
    customer_number, org_number, email = cell("customer_number_col"), cell("org_number_col"), cell("email_col")
    country_raw, vat_number, type_raw = cell("country_col"), cell("vat_number_col"), cell("customer_type_col")

    private_person = _private_person_flag(type_raw) if type_is_flag else None
    explicit_type: ImportedCustomerType | None = None
    if private_person:
      explicit_type = "individual"
    elif private_person is None and type_raw:
      explicit_type = _TYPE_WORDS.get(_word(type_raw))
    customer_type = explicit_type or classify_customer(org_number=org_number, vat_number=vat_number, country=country_raw)
    # Not a private person, so a personnummer-shaped number is a sole trader's org number.
    if private_person is False and customer_type == "individual":
      customer_type = "swedish_business"
    any_business = private_person is False or (private_person is None and says_only_company(type_raw))

    # A name that is no country is kept as typed, so the preview can show it on the flagged row.
    derived_country = None if country_raw else default_country_for_party(customer_type, vat_number)
    country = (normalize_country_code(country_raw) or js_trim(country_raw)) if country_raw else derived_country or "SE"

    # Each error names the column and the value, so a wrong column reads as one.
    errors: list[str] = []
    if email and not _is_email(email):
      errors.append(f'Ogiltig e-postadress "{email}" i kolumnen "{header("email_col")}"')
    if country_raw and not normalize_country_code(country_raw):
      errors.append(f'Okänt land "{js_trim(country_raw)}" i kolumnen "{header("country_col")}" (ange landskod, t.ex. SE eller DE)')
    elif not country_raw and not derived_country:
      errors.append("Land saknas (ange landskod, t.ex. NO eller US)")
    elif issue := check_country_consistency(party_type=customer_type, country=country, vat_number=vat_number):
      errors.append(COUNTRY_CONSISTENCY_MESSAGES[issue]["sv"])
    if customer_number and len(customer_number) > _CUSTOMER_NUMBER_MAX_LENGTH:
      errors.append(f'Kundnumret i kolumnen "{header("customer_number_col")}" får vara högst {_CUSTOMER_NUMBER_MAX_LENGTH} tecken')
    if org_number and (not _is_org_number_shaped(org_number) or _is_unreadable_swedish_number(customer_type, org_number)):
      errors.append(f'Ogiltigt org-/personnummer "{org_number}" i kolumnen "{header("org_number_col")}"')
    if is_org_number_refused_on_individual(customer_type, org_number):
      errors.append(_INDIVIDUAL_ORG_NUMBER_ERROR)

    rows.append(
      {
        "row_index": i + 2,
        "name": name,
        "customer_type": customer_type,
        "customer_type_stated": stated_type(only_company=any_business, names_type=explicit_type is not None),
        "country_stated": country_raw is not None,
        "customer_number": customer_number,
        "org_number": org_number,
        "email": email,
        "phone": cell("phone_col"),
        "address_line1": cell("address_line1_col"),
        "address_line2": cell("address_line2_col"),
        "postal_code": cell("postal_code_col"),
        "city": cell("city_col"),
        "country": country,
        "vat_number": vat_number,
        "default_payment_terms": parse_payment_terms(cell("payment_terms_col")),
        "notes": cell("notes_col"),
        "is_valid": not errors,
        "validation_errors": errors,
      }
    )

  if not rows:
    warnings.append(_NO_CUSTOMERS)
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
