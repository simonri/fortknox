"""Customer register files (port of src/lib/import/customers/__tests__/column-detector.test.ts, parser.test.ts and
parser-csv-shapes.test.ts)."""

import csv
import io
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from api.sie.customers.column_detector import detect_customer_columns
from api.sie.customers.parser import parse_customers_file
from api.sie.customers.types import ParsedCustomersFile
from api.tests.import_export.workbooks import xlsx

# Below it the review step has the user map the columns by hand (COLUMN_MAPPING_CONFIDENCE, register-import-flow.ts).
MAPPING_CONFIDENCE = 0.8


def _found(headers: Sequence[str]) -> dict[str, str]:
  """The header each field is read from."""
  columns: Mapping[str, Any] = detect_customer_columns(headers)
  return {key.removesuffix("_col"): headers[index] for key, index in columns.items() if key != "confidence" and index is not None and index >= 0}


def _parse(*rows: Sequence[Any]) -> ParsedCustomersFile:
  return parse_customers_file(xlsx(rows, "Kunder"), "kunder.xlsx")


def _column(result: ParsedCustomersFile, *keys: str) -> list[Any]:
  return [row[keys[0]] if len(keys) == 1 else tuple(row[key] for key in keys) for row in map(dict, result["rows"])]


class TestDetectCustomerColumns:
  @pytest.mark.parametrize(
    ("headers", "expected"),
    [
      (
        ["Namn", "Orgnr", "E-post", "Telefon", "Adress", "Postnr", "Ort"],
        ["name", "org_number", "email", "phone", "address_line1", "postal_code", "city"],
      ),
      (["Customer Name", "Organization Number", "Email", "Phone"], ["name", "org_number", "email", "phone"]),
      (["Namn", "Adress", "C/O"], ["name", "address_line1", "address_line2"]),
      # Visma Administration and Spiris lead with a record number, which is no name (#2548).
      (
        ["Customer number", "Customer name", "Corporate identity number", "VAT number", "Address", "Postal code", "City", "E-mail", "Phone"],
        ["customer_number", "name", "org_number", "vat_number", "address_line1", "postal_code", "city", "email", "phone"],
      ),
      (
        ["Kundnummer", "Kundnamn", "Organisationsnummer", "Momsregistreringsnummer", "Adress 1", "Postnummer", "Ort", "E-post", "Telefon"],
        ["customer_number", "name", "org_number", "vat_number", "address_line1", "postal_code", "city", "email", "phone"],
      ),
      (["Kundnr", "Namn", "Orgnr"], ["customer_number", "name", "org_number"]),
      (["Namn", "Adress", "Country", "Postnr"], ["name", "address_line1", "country", "postal_code"]),
      (["Namn", "Adress 2", "Postnr"], ["name", "address_line2", "postal_code"]),
      (
        ["Namn", "Organisationsnummer", "Telefonnummer", "Postnummer", "Momsnr"],
        ["name", "org_number", "phone", "postal_code", "vat_number"],
      ),
    ],
    ids=["swedish", "english", "care of", "visma in english", "visma in swedish", "short number", "country", "line 2 alone", "other numbers"],
  )
  def test_reads_each_column_as_its_header_says(self, headers: list[str], expected: list[str]) -> None:
    assert _found(headers) == dict(zip(expected, headers, strict=True))

  @pytest.mark.parametrize(
    "headers",
    [
      ["Namn", "Orgnr", "E-post", "Telefon", "Adress", "Postnr", "Ort"],
      ["Customer number", "Customer name", "Corporate identity number", "VAT number", "Address", "Postal code", "City", "E-mail", "Phone"],
      ["Kundnummer", "Kundnamn", "Organisationsnummer", "Momsregistreringsnummer", "Adress 1", "Postnummer", "Ort", "E-post", "Telefon"],
    ],
  )
  def test_is_sure_of_a_register_with_the_usual_columns(self, headers: list[str]) -> None:
    assert detect_customer_columns(headers)["confidence"] >= MAPPING_CONFIDENCE

  def test_leaves_the_columns_a_file_lacks_empty(self) -> None:
    columns = detect_customer_columns(["Kundnamn"])
    assert (columns["name_col"], columns["email_col"], columns["org_number_col"]) == (0, None, None)

  @pytest.mark.parametrize("headers", [["ColA", "ColB"], ["Kundnummer", "Postnr"]])
  def test_without_a_name_it_is_sure_of_nothing_and_claims_no_column_as_one(self, headers: list[str]) -> None:
    columns = detect_customer_columns(headers)
    assert (columns["name_col"], columns["confidence"]) == (-1, 0)

  def test_does_not_read_privat_as_a_vat_number(self) -> None:
    columns = detect_customer_columns(["Kundnamn", "Privat", "Orgnr"])
    assert (columns["vat_number_col"], columns["org_number_col"]) == (None, 2)

  def test_has_the_user_confirm_a_name_guessed_from_part_of_a_word(self) -> None:
    columns = detect_customer_columns(["Kundregister", "Orgnr", "E-post", "Telefon", "Adress", "Postnr", "Ort"])
    assert columns["name_col"] == 0
    assert columns["confidence"] < MAPPING_CONFIDENCE

  def test_the_spiris_customer_register_export(self) -> None:
    """PH 204: InvoicePostalCode used to win the e-mail column, so every row failed the e-mail check."""
    headers = [
      *("IsActive", "CustomerNumber", "Namn", "IsPrivatePerson", "CorporateIdentityNumber", "Postadress 1", "Postadress 2", "InvoicePostalCode"),
      *("InvoiceCity", "InvoiceCountryCode", "SalesDocumentLanguage", "EdiGlnNumber", "VatNumber", "Telephone", "MobilePhone", "EmailAddress"),
      *("CcEmailAddresses", "WwwAddress", "Note", "ForceBookkeepVat", "ReverseChargeOnConstructionServices", "ContactPersonName", "ContactPersonEmail"),
      *("ContactPersonPhone", "ContactPersonMobile", "TermOfDeliveryCode", "DeliveryMethodCode", "DeliveryCustomerName", "DeliveryAddress1"),
      *("DeliveryAddress2", "DeliveryPostalCode", "DeliveryCity", "DeliveryCountryCode", "TermsofPaymentCode", "CurrencyCode", "PayToAccount"),
      *("DiscountPercentage", "CustomerLabels"),
    ]
    found = _found(headers)
    found.pop("payment_terms", None)
    assert found == {
      "name": "Namn",
      "customer_number": "CustomerNumber",
      "org_number": "CorporateIdentityNumber",
      "customer_type": "IsPrivatePerson",
      "email": "EmailAddress",
      "phone": "Telephone",
      "address_line1": "Postadress 1",
      "address_line2": "Postadress 2",
      "postal_code": "InvoicePostalCode",
      "city": "InvoiceCity",
      "country": "InvoiceCountryCode",
      "vat_number": "VatNumber",
      "notes": "Note",
    }
    assert detect_customer_columns(headers)["confidence"] >= MAPPING_CONFIDENCE

  def test_never_fills_the_invoice_address_from_a_delivery_or_web_address(self) -> None:
    found = _found(["Namn", "WwwAddress", "DeliveryAddress1", "Leveransort", "Fakturaadress", "Ort"])
    assert (found["address_line1"], found["city"]) == ("Fakturaadress", "Ort")
    assert "address_line1" not in _found(["Namn", "WwwAddress", "DeliveryAddress1"])


class TestParseCustomersFile:
  def test_reads_a_swedish_register(self) -> None:
    result = _parse(
      ["Namn", "Orgnr", "E-post", "Telefon", "Adress", "Postnr", "Ort"],
      ["Acme AB", "5560217780", "kontakt@acme.se", "0701234567", "Storgatan 1", "11122", "Stockholm"],
      ["Beta AB", "5562345678", "info@beta.se", "0709876543", "Vasagatan 2", "11329", "Stockholm"],
    )
    assert result["total_rows"] == 2
    assert _column(result, "name", "org_number", "email", "phone", "address_line1", "postal_code", "city", "is_valid") == [
      ("Acme AB", "5560217780", "kontakt@acme.se", "0701234567", "Storgatan 1", "11122", "Stockholm", True),
      ("Beta AB", "5562345678", "info@beta.se", "0709876543", "Vasagatan 2", "11329", "Stockholm", True),
    ]

  def test_tells_a_company_from_a_person_by_the_number(self) -> None:
    result = _parse(["Namn", "Orgnr"], ["Acme AB", "5560217780"], ["Sven Svensson", "198001011234"])
    assert _column(result, "customer_type") == ["swedish_business", "individual"]

  def test_reads_an_eu_business_from_its_vat_number(self) -> None:
    result = _parse(["Namn", "VAT"], ["Müller GmbH", "DE123456789"])
    assert _column(result, "customer_type", "vat_number") == [("eu_business", "DE123456789")]

  def test_skips_a_row_without_a_name(self) -> None:
    result = _parse(["Namn", "E-post"], ["Acme AB", "a@a.se"], ["", "b@b.se"], ["Beta AB", "c@c.se"])
    assert result["total_rows"] == 2
    assert _column(result, "name") == ["Acme AB", "Beta AB"]

  def test_flags_an_e_mail_address_that_is_none(self) -> None:
    result = _parse(["Namn", "E-post"], ["Acme AB", "not-an-email"])
    assert _column(result, "is_valid", "validation_errors") == [(False, ['Ogiltig e-postadress "not-an-email" i kolumnen "E-post"'])]

  def test_reads_payment_terms_with_the_word_for_days(self) -> None:
    result = _parse(["Namn", "Betalningsvillkor"], ["Acme AB", "45 dagar"], ["Beta AB", ""])
    # None: the customer card or the company decides.
    assert _column(result, "default_payment_terms") == [45, None]

  def test_warns_of_a_file_with_no_rows(self) -> None:
    result = _parse(["Namn", "Orgnr"])
    assert (result["total_rows"], result["warnings"]) == (0, ["Filen innehåller för få rader."])

  def test_takes_the_type_the_file_states(self) -> None:
    result = _parse(["Namn", "Kundtyp"], ["Acme AB", "aktiebolag"], ["Sven", "privatperson"])
    assert _column(result, "customer_type") == ["swedish_business", "individual"]

  def test_flags_a_person_with_an_organisation_number(self) -> None:
    result = _parse(["Namn", "Orgnr", "Kundtyp"], ["Sven", "5560217780", "privatperson"], ["Stina", "198001011234", "privatperson"])
    assert _column(result, "is_valid") == [False, True]
    assert "privatperson har inget organisationsnummer" in " ".join(result["rows"][0]["validation_errors"])

  def test_names_a_row_by_its_place_in_the_sheet(self) -> None:
    assert _column(_parse(["Namn"], ["Acme AB"], ["Beta AB"]), "row_index") == [2, 3]

  def test_keeps_swedish_letters_of_a_utf8_csv(self) -> None:
    result = parse_customers_file("Namn,Ort\nAcme AB,GÖTEBORG\nBeta AB,HISINGS KÄRRA\n".encode(), "kunder.csv")
    assert _column(result, "city") == ["GÖTEBORG", "HISINGS KÄRRA"]

  def test_reads_a_country_as_its_code_and_flags_a_name_that_is_none(self) -> None:
    result = _parse(
      ["Namn", "Orgnr", "Land"],
      ["Acme AB", "5560217780", "Sverige"],
      ["Muster GmbH", "", "Tyskland"],
      ["Nowhere Ltd", "", "Atlantis"],
      ["Blank AB", "5562345678", ""],
    )
    assert _column(result, "country") == ["SE", "DE", "Atlantis", "SE"]
    assert not result["rows"][2]["is_valid"]
    assert "Okänt land" in " ".join(result["rows"][2]["validation_errors"])

  def test_takes_a_missing_country_from_the_type_and_flags_one_that_contradicts_it(self) -> None:
    result = _parse(
      ["Namn", "Kundtyp", "Land", "VAT-nummer"],
      ["Muster GmbH", "eu_business", "", "DE811234567"],
      ["Falsch GmbH", "eu_business", "Sverige", "DE811234567"],
      ["Far Ltd", "non_eu_business", "", ""],
      ["Acme AB", "swedish_business", "", ""],
    )
    assert _column(result, "country", "is_valid") == [("DE", True), ("SE", False), ("SE", False), ("SE", True)]
    assert "EU-företag" in " ".join(result["rows"][1]["validation_errors"])
    assert "Land saknas" in " ".join(result["rows"][2]["validation_errors"])

  def test_marks_the_type_and_country_the_row_states_not_the_ones_it_fills_in(self) -> None:
    """An update writes only a stated type and country."""
    marks = ("customer_type", "customer_type_stated", "country", "country_stated")
    typed = _parse(
      ["Namn", "Kundtyp", "Land", "VAT-nummer"],
      ["Muster GmbH", "eu_business", "DE", "DE811234567"],
      ["Müller GmbH", "", "", "DE811234567"],
      ["Acme AB", "", "", ""],
      ["Okänd AB", "B2B", "Sverige", ""],
      ["Bolaget AB", "Aktiebolag", "", ""],
      ["Någon firma", "Företag", "", ""],
    )
    assert _column(typed, *marks) == [
      ("eu_business", "type", "DE", True),
      # Read from the VAT number, which states neither.
      ("eu_business", None, "DE", False),
      ("swedish_business", None, "SE", False),
      # A type the parser does not know states none.
      ("swedish_business", None, "SE", True),
      ("swedish_business", "type", "SE", False),
      # Any company: a new customer is read as Swedish, an update keeps a company's kind.
      ("swedish_business", "business", "SE", False),
    ]
    assert all(_column(typed, "is_valid"))
    flagged = _parse(["Namn", "Privatperson"], ["Lars Öberg", "Ja"], ["Ekfirman", "Nej"], ["Vem AB", ""])
    assert _column(flagged, *marks) == [
      ("individual", "type", "SE", False),
      ("swedish_business", "business", "SE", False),
      ("swedish_business", None, "SE", False),
    ]

  def test_shows_the_rows_when_no_column_is_the_name(self) -> None:
    result = _parse(["Kundnummer", "Postnr"], ["K-001", "11122"])
    assert (result["detected_columns"]["name_col"], result["detected_columns"]["confidence"]) == (-1, 0)
    assert _column(result, "name") == ["K-001"]

  def test_reads_the_customer_number(self) -> None:
    result = _parse(["Kundnummer", "Kundnamn", "Orgnr"], [1001, "Acme AB", "5560217780"], ["K-2", "Beta AB", "5562345678"], ["", "Gamma AB", "5561234567"])
    assert _column(result, "customer_number", "is_valid") == [("1001", True), ("K-2", True), (None, True)]

  def test_flags_a_customer_number_over_32_characters(self) -> None:
    result = _parse(["Kundnummer", "Kundnamn"], ["K" * 33, "Acme AB"], ["K" * 32, "Beta AB"])
    assert _column(result, "is_valid", "validation_errors") == [
      (False, ['Kundnumret i kolumnen "Kundnummer" får vara högst 32 tecken']),
      (True, []),
    ]

  def test_reads_a_company_number_written_with_16_first_as_a_companys(self) -> None:
    result = _parse(["Namn", "Orgnr"], ["Acme AB", "165566778899"], ["Acme Två AB", "16556677-8899"])
    assert _column(result, "customer_type", "is_valid") == [("swedish_business", True)] * 2

  def test_refuses_a_number_that_is_neither_a_companys_nor_a_persons(self) -> None:
    result = _parse(["Namn", "Orgnr"], ["Momsnummer AB", "556677889901"], ["Dag 32", "8001321234"], ["Foreign digits", "12345678"])
    assert _column(result, "is_valid") == [False, False, True]
    assert _column(result, "customer_type")[:2] == ["swedish_business"] * 2
    assert 'Ogiltigt org-/personnummer "556677889901" i kolumnen "Orgnr"' in result["rows"][0]["validation_errors"]


def _csv(rows: Sequence[Sequence[str]], separator: str) -> str:
  out = io.StringIO()
  csv.writer(out, delimiter=separator, lineterminator="\r\n").writerows(rows)
  return out.getvalue()


SWEDISH_EXCEL = [
  ["Kundnummer", "Namn", "Organisationsnummer", "Adress", "Postnummer", "Ort", "Land", "Telefon", "E-post"],
  ["1", "Åkesson Bygg AB", "556677-8899", "Storgatan 1", "123 45", "Göteborg", "Sverige", "0701234567", "info@akesson.example"],
  ["2", "Öberg; Lars", "19800101-1234", "Box 12", "411 01", "Malmö", "Sverige", "031-123456", "lars@oberg.example"],
]
SPIRIS_HEADERS = [
  *("IsActive", "CustomerNumber", "Namn", "IsPrivatePerson", "CorporateIdentityNumber", "Postadress 1", "Postadress 2", "InvoicePostalCode", "InvoiceCity"),
  *("InvoiceCountryCode", "VatNumber", "Telephone", "MobilePhone", "EmailAddress", "WwwAddress", "Note", "DeliveryAddress1", "DeliveryPostalCode"),
  *("DeliveryCity", "TermsofPaymentCode", "CurrencyCode"),
]
SPIRIS_CUSTOMERS: list[dict[str, str]] = [
  {
    "CustomerNumber": "1",
    "Namn": "Kommunen, Kulturförvaltningen",
    "IsPrivatePerson": "False",
    "CorporateIdentityNumber": "212000-0001",
    "Postadress 1": "Box 1, plan 2",
    "InvoicePostalCode": "123 45",
    "InvoiceCity": "Göteborg",
    "InvoiceCountryCode": "SE",
    "VatNumber": "SE212000000101",
    "Telephone": "031-100000",
    "EmailAddress": "kultur@kommun.example",
    "WwwAddress": "www.kommun.example",
    "Note": "Fakturera via e-post, alltid",
    "DeliveryAddress1": "Lagerplan 3",
    "DeliveryCity": "Mölndal",
    "TermsofPaymentCode": "30",
    "CurrencyCode": "SEK",
  },
  {
    "CustomerNumber": "2",
    "Namn": "Lars Öberg",
    "IsPrivatePerson": "True",
    "Postadress 1": "Hemgatan 2",
    "InvoicePostalCode": "411 01",
    "InvoiceCity": "Malmö",
    "InvoiceCountryCode": "SE",
    "EmailAddress": "lars@example.se",
    "CurrencyCode": "SEK",
  },
  {
    "CustomerNumber": "3",
    "Namn": "Muster Reisen GmbH",
    "IsPrivatePerson": "False",
    "Postadress 1": "Hauptstr. 3",
    "InvoicePostalCode": "10115",
    "InvoiceCity": "Berlin",
    "InvoiceCountryCode": "DE",
    "VatNumber": "DE811234567",
    "EmailAddress": "info@muster.example",
    "CurrencyCode": "EUR",
  },
  {
    "CustomerNumber": "4",
    "Namn": "Ekfirman",
    "IsPrivatePerson": "False",
    "CorporateIdentityNumber": "800101-1234",
    "Postadress 1": "Ekvägen 4",
    "InvoicePostalCode": "222 22",
    "InvoiceCity": "Lund",
    "InvoiceCountryCode": "SE",
    "EmailAddress": "ek@firman.example",
    "CurrencyCode": "SEK",
  },
]
SPIRIS = [SPIRIS_HEADERS, *([{"IsActive": "True", **customer}.get(header, "") for header in SPIRIS_HEADERS] for customer in SPIRIS_CUSTOMERS)]
# Not a private person, so the personnummer-shaped number of the last is a sole trader's organisation number.
SPIRIS_TYPES = ["swedish_business", "individual", "eu_business", "swedish_business"]


class TestCsvShapes:
  """The CSV files people upload (PH 204); every name and number is made up."""

  def test_excels_ansi_csv(self) -> None:
    result = parse_customers_file(_csv(SWEDISH_EXCEL, ";").encode("cp1252"), "kunder.csv")
    assert result["headers"][0] == "Kundnummer"
    assert _column(result, "name", "city", "phone", "customer_type", "is_valid") == [
      ("Åkesson Bygg AB", "Göteborg", "0701234567", "swedish_business", True),
      ("Öberg; Lars", "Malmö", "031-123456", "individual", True),
    ]
    assert result["detected_columns"]["confidence"] >= MAPPING_CONFIDENCE

  def test_excels_utf8_csv_with_its_byte_order_mark(self) -> None:
    result = parse_customers_file(_csv(SWEDISH_EXCEL, ";").encode("utf-8-sig"), "kunder.csv")
    assert (result["headers"][0], result["detected_columns"]["customer_number_col"]) == ("Kundnummer", 0)
    assert _column(result, "customer_number", "city", "is_valid") == [("1", "Göteborg", True), ("2", "Malmö", True)]

  def test_a_comma_file_with_a_quoted_cell(self) -> None:
    rows = [["Namn", "Orgnr", "Adress", "Postnr", "Ort", "E-post"], ["Acme AB", "5560217780", "Gatan 4, lgh 1101", "11122", "Stockholm", "a@acme.example"]]
    result = parse_customers_file(_csv(rows, ",").encode(), "kunder.csv")
    assert _column(result, "address_line1", "city", "is_valid") == [("Gatan 4, lgh 1101", "Stockholm", True)]

  def test_a_fortnox_register_with_invoice_and_delivery_addresses(self) -> None:
    rows = [
      [
        *("Kundnr", "Namn", "Org-/personnummer", "Fakturaadress", "Fakturaadress 2", "Postnr", "Ort", "Land", "Telefon 1", "E-post", "Momsreg.nr", "Typ"),
        *("Leveransadress", "Leverans ort"),
      ],
      [
        *("10", "Kund Ett AB", "556677-8899", "Fakturagatan 1", "c/o Ekonomi", "123 45", "Lund", "Sverige", "046-123456", "faktura@ett.example"),
        *("SE556677889901", "Företag", "Lagervägen 9", "Eslöv"),
      ],
      ["11", "Anna Andersson", "19800101-1234", "Hemvägen 2", "", "222 22", "Lund", "Sverige", "", "anna@example.se", "", "Privat", "", ""],
    ]
    result = parse_customers_file(_csv(rows, ";").encode("cp1252"), "kundregister.csv")
    assert _column(result, "customer_number", "address_line1", "address_line2", "city", "vat_number", "customer_type", "is_valid") == [
      ("10", "Fakturagatan 1", "c/o Ekonomi", "Lund", "SE556677889901", "swedish_business", True),
      ("11", "Hemvägen 2", None, "Lund", None, "individual", True),
    ]

  def test_the_spiris_export(self) -> None:
    result = parse_customers_file(_csv(SPIRIS, ",").encode(), "customers.csv")
    assert _column(result, "validation_errors") == [[]] * 4
    assert result["detected_columns"]["confidence"] >= MAPPING_CONFIDENCE
    assert _column(result, "customer_type") == SPIRIS_TYPES
    assert result["rows"][2]["country"] == "DE"
    expected = {
      "name": "Kommunen, Kulturförvaltningen",
      "customer_number": "1",
      "org_number": "212000-0001",
      "vat_number": "SE212000000101",
      "email": "kultur@kommun.example",
      "address_line1": "Box 1, plan 2",
      "postal_code": "123 45",
      "city": "Göteborg",
      "phone": "031-100000",
      "notes": "Fakturera via e-post, alltid",
    }
    assert expected.items() <= dict(result["rows"][0]).items()

  def test_the_spiris_export_saved_again_by_swedish_excel(self) -> None:
    words = {"True": "SANT", "False": "FALSKT"}
    result = parse_customers_file(_csv([[words.get(cell, cell) for cell in row] for row in SPIRIS], ";").encode("cp1252"), "customers.csv")
    assert _column(result, "customer_type", "is_valid") == [(customer_type, True) for customer_type in SPIRIS_TYPES]
    assert result["rows"][1]["city"] == "Malmö"


class TestAColumnTheDataContradicts:
  """A header that reads as an e-mail address over a column of postal codes (PH 204)."""

  FILE = _csv([["Namn", "Epost-kod", "Ort"], ["Acme AB", "123 45", "Lund"], ["Beta AB", "411 01", "Malmö"]], ";").encode()

  def test_is_left_out_with_a_warning_and_sent_to_the_mapping_step(self) -> None:
    result = parse_customers_file(self.FILE, "kunder.csv")
    assert result["detected_columns"]["email_col"] is None
    assert result["detected_columns"]["confidence"] < MAPPING_CONFIDENCE
    assert 'Kolumnen "Epost-kod" läses inte in som E-post' in " ".join(result["warnings"])
    assert _column(result, "is_valid", "email") == [(True, None)] * 2

  def test_is_read_when_the_user_chose_it_and_each_row_says_what_is_wrong(self) -> None:
    detected = parse_customers_file(self.FILE, "kunder.csv")["detected_columns"]
    result = parse_customers_file(self.FILE, "kunder.csv", {**detected, "email_col": 1})
    assert result["warnings"] == []
    assert not result["rows"][0]["is_valid"]
    assert result["rows"][0]["validation_errors"] == ['Ogiltig e-postadress "123 45" i kolumnen "Epost-kod"']

  def test_stands_when_only_one_cell_is_wrong(self) -> None:
    rows = [["Namn", "E-post"], ["Acme AB", "info@acme.example"], ["Beta AB", "inte-en-adress"]]
    result = parse_customers_file(_csv(rows, ";").encode(), "kunder.csv")
    assert (result["detected_columns"]["email_col"], result["warnings"]) == (1, [])
    assert _column(result, "is_valid") == [True, False]
