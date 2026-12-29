"""Supplier register files (port of src/lib/import/suppliers/__tests__/column-detector.test.ts and parser.test.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from api.sie.suppliers.column_detector import detect_supplier_columns
from api.sie.suppliers.parser import parse_suppliers_file
from api.sie.suppliers.types import ParsedSuppliersFile
from api.tests.import_export.workbooks import xlsx

# Below it the review step has the user map the columns by hand (COLUMN_MAPPING_CONFIDENCE, register-import-flow.ts).
MAPPING_CONFIDENCE = 0.8

SWEDISH = ["Namn", "Orgnr", "Bankgiro", "Plusgiro", "IBAN", "BIC", "E-post"]
# Visma Administration and Spiris lead with a record number, which is no name (#2548).
VISMA_ENGLISH = [
  *("Supplier number", "Supplier name", "Corporate identity number", "VAT number", "Address"),
  *("Postal code", "City", "E-mail", "Phone", "Bankgiro"),
]
VISMA_SWEDISH = [
  *("Leverantörsnummer", "Leverantörsnamn", "Organisationsnummer", "Momsregistreringsnummer", "Adress 1"),
  *("Postnummer", "Ort", "E-post", "Telefon", "Bankgiro"),
]


def _found(headers: Sequence[str]) -> dict[str, int]:
  """The place of each column found."""
  columns: Mapping[str, Any] = detect_supplier_columns(headers)
  return {key.removesuffix("_col"): index for key, index in columns.items() if key != "confidence" and index is not None and index >= 0}


def _parse(*rows: Sequence[Any]) -> ParsedSuppliersFile:
  return parse_suppliers_file(xlsx(rows, "Leverantörer"), "lev.xlsx")


def _column(result: ParsedSuppliersFile, *keys: str) -> list[Any]:
  return [row[keys[0]] if len(keys) == 1 else tuple(row[key] for key in keys) for row in map(dict, result["rows"])]


class TestDetectSupplierColumns:
  @pytest.mark.parametrize(
    ("headers", "expected"),
    [
      (SWEDISH, {"name": 0, "org_number": 1, "bankgiro": 2, "plusgiro": 3, "iban": 4, "bic": 5, "email": 6}),
      (["Leverantör", "Orgnummer", "Bankgiro"], {"name": 0, "org_number": 1, "bankgiro": 2}),
      (["Namn", "Plusgiro", "Bankgiro"], {"name": 0, "plusgiro": 1, "bankgiro": 2}),
      *(
        (
          headers,
          {"name": 1, "org_number": 2, "vat_number": 3, "address_line1": 4, "postal_code": 5, "city": 6, "email": 7, "phone": 8, "bankgiro": 9},
        )
        for headers in (VISMA_ENGLISH, VISMA_SWEDISH)
      ),
      (["Namn", "Adress", "Country", "Postnr"], {"name": 0, "address_line1": 1, "country": 2, "postal_code": 3}),
      (["Namn", "Address line 2", "Postnr"], {"name": 0, "address_line2": 1, "postal_code": 2}),
    ],
    ids=["swedish", "supplier as the name", "plusgiro first", "visma in english", "visma in swedish", "country", "line 2 alone"],
  )
  def test_reads_each_column_as_its_header_says(self, headers: list[str], expected: dict[str, int]) -> None:
    assert _found(headers) == expected

  @pytest.mark.parametrize("headers", [SWEDISH, VISMA_ENGLISH, VISMA_SWEDISH])
  def test_is_sure_of_a_register_with_the_usual_columns(self, headers: list[str]) -> None:
    assert detect_supplier_columns(headers)["confidence"] >= MAPPING_CONFIDENCE

  @pytest.mark.parametrize("headers", [["ColA", "ColB"], ["Leverantörsnummer", "Bankgiro"]])
  def test_without_a_name_it_is_sure_of_nothing_and_claims_no_column_as_one(self, headers: list[str]) -> None:
    columns = detect_supplier_columns(headers)
    assert (columns["name_col"], columns["confidence"]) == (-1, 0)

  def test_has_the_user_confirm_a_name_guessed_from_part_of_a_word(self) -> None:
    columns = detect_supplier_columns(["Leverantörsuppgifter", "Orgnr", "E-post", "Telefon", "Adress", "Postnr", "Ort"])
    assert columns["name_col"] == 0
    assert columns["confidence"] < MAPPING_CONFIDENCE


class TestParseSuppliersFile:
  def test_reads_a_swedish_register_with_its_payment_details(self) -> None:
    result = _parse(SWEDISH[:6], ["Acme AB", "5560217780", "123-4567", "12 34 56-7", "SE3550000000054910000003", "ESSESESS"])
    assert _column(result, "name", "bankgiro", "plusgiro", "iban", "bic", "is_valid") == [
      ("Acme AB", "123-4567", "123456-7", "SE3550000000054910000003", "ESSESESS", True)
    ]

  def test_reads_an_eu_business_from_its_vat_number_which_states_neither_type_nor_country(self) -> None:
    result = _parse(["Namn", "VAT"], ["Müller GmbH", "DE123456789"])
    assert _column(result, "supplier_type", "supplier_type_stated", "country_stated", "default_currency_stated") == [("eu_business", None, False, False)]

  def test_flags_an_iban_that_is_none(self) -> None:
    result = _parse(["Namn", "IBAN"], ["Acme AB", "NOT-AN-IBAN"])
    assert _column(result, "is_valid", "validation_errors") == [(False, ['Ogiltigt IBAN "NOT-AN-IBAN" i kolumnen "IBAN"'])]

  def test_takes_kronor_for_a_missing_or_unknown_currency(self) -> None:
    """An update writes only a currency the file states."""
    result = _parse(["Namn", "Valuta"], ["Acme AB", ""], ["Beta AB", "XYZ"], ["Gamma AB", "EUR"])
    assert _column(result, "default_currency", "default_currency_stated") == [("SEK", False), ("SEK", False), ("EUR", True)]

  def test_marks_the_type_and_country_the_row_states_not_the_ones_it_fills_in(self) -> None:
    result = _parse(["Namn", "Typ", "Land"], ["Acme AB", "EU", "DE"], ["Beta AB", "Företag", ""], ["Gamma AB", "", "SE"], ["Delta AB", "Leverantör", ""])
    assert _column(result, "supplier_type", "supplier_type_stated", "country", "country_stated") == [
      ("eu_business", "type", "DE", True),
      # Any company: a new supplier is read as Swedish.
      ("swedish_business", "business", "SE", False),
      ("swedish_business", None, "SE", True),
      ("swedish_business", None, "SE", False),
    ]

  def test_skips_a_row_without_a_name(self) -> None:
    result = _parse(["Namn"], ["Acme AB"], [""], ["Beta AB"])
    assert (result["total_rows"], _column(result, "name")) == (2, ["Acme AB", "Beta AB"])

  def test_takes_the_spaces_out_of_a_bankgiro_number(self) -> None:
    assert _column(_parse(["Namn", "Bankgiro"], ["Acme AB", "5402 9685"]), "bankgiro") == ["54029685"]

  @pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
  def test_keeps_the_swedish_letters_of_a_csv(self, encoding: str) -> None:
    result = parse_suppliers_file("Namn,Ort\nExempel AB,GÖTEBORG\nKärra AB,HISINGS KÄRRA\n".encode(encoding), "lev.csv")
    assert _column(result, "name", "city") == [("Exempel AB", "GÖTEBORG"), ("Kärra AB", "HISINGS KÄRRA")]

  def test_shows_the_rows_when_no_column_is_the_name(self) -> None:
    result = _parse(["Leverantörsnummer", "Bankgiro"], ["LEV-001", "123-4567"])
    assert (result["detected_columns"]["name_col"], result["detected_columns"]["confidence"]) == (-1, 0)
    assert _column(result, "name") == ["LEV-001"]

  def test_leaves_out_an_e_mail_column_that_holds_no_address(self) -> None:
    """The mapping step then opens with it empty, not a review step of rows nobody can fix (PH 204)."""
    result = _parse(["Namn", "Epost-kod", "IBAN"], ["Acme AB", "123 45", "SE3550000000054910000003"], ["Beta AB", "411 01", ""])
    columns = result["detected_columns"]
    assert (columns["email_col"], columns["iban_col"]) == (None, 2)
    assert columns["confidence"] < MAPPING_CONFIDENCE
    assert 'Kolumnen "Epost-kod" läses inte in som E-post' in " ".join(result["warnings"])
    assert all(_column(result, "is_valid"))
