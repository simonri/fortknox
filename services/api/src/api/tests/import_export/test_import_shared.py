"""Ports of src/lib/import/shared/__tests__/classify.test.ts and column-utils.test.ts: the party type and the columns the
register imports read from a file."""

import pytest
from api.sie.shared.classify import classify_customer, classify_supplier
from api.sie.shared.column_utils import EXTERNAL_NUMBER_KEYWORDS, ColumnMatch, find_column, find_column_match, match_tier, normalize


class TestClassify:
  @pytest.mark.parametrize(
    ("org_number", "vat_number", "country", "expected"),
    [
      ("198001011234", None, None, "individual"),
      ("5560217780", None, None, "swedish_business"),
      (None, "DE123456789", None, "eu_business"),
      (None, "NO12345678", None, "non_eu_business"),
      ("5560217780", "SE556021778001", None, "swedish_business"),
      # Ten digits whose third and fourth are a month.
      ("8001011234", None, None, "individual"),
      (None, None, None, "swedish_business"),
      (None, None, "DE", "eu_business"),
      (None, None, "Norge", "non_eu_business"),
    ],
  )
  def test_customer(self, org_number: str | None, vat_number: str | None, country: str | None, expected: str) -> None:
    assert classify_customer(org_number=org_number, vat_number=vat_number, country=country) == expected

  @pytest.mark.parametrize(
    ("org_number", "vat_number", "expected"),
    [
      # Never a private person.
      ("198001011234", None, "swedish_business"),
      (None, "FR12345678901", "eu_business"),
      (None, "GB123456789", "non_eu_business"),
      # Northern Ireland.
      (None, "XI123456789", "eu_business"),
      (None, None, "swedish_business"),
    ],
  )
  def test_supplier(self, org_number: str | None, vat_number: str | None, expected: str) -> None:
    assert classify_supplier(org_number=org_number, vat_number=vat_number) == expected


class TestNormalize:
  def test_lower_cases_and_collapses_separators(self) -> None:
    assert normalize("  C/O ") == "c o"
    assert normalize("Address_Line-2") == "address line 2"

  @pytest.mark.parametrize(
    ("header", "expected"),
    [
      ("InvoicePostalCode", "invoice postal code"),
      ("CorporateIdentityNumber", "corporate identity number"),
      ("VATNumber", "vat number"),
      ("DeliveryAddress1", "delivery address1"),
    ],
  )
  def test_splits_camel_case(self, header: str, expected: str) -> None:
    # Spiris writes its customer export's headers in PascalCase.
    assert normalize(header) == expected

  @pytest.mark.parametrize(
    ("header", "expected"),
    [("ORGNR", "orgnr"), ("Organisationsnummer", "organisationsnummer"), ("E-POST", "e post"), ("Postadress 1", "postadress 1")],
  )
  def test_leaves_capitals_and_compounds_whole(self, header: str, expected: str) -> None:
    assert normalize(header) == expected


class TestMatchTier:
  @pytest.mark.parametrize(
    ("header", "keywords", "tier"),
    [
      ("Supplier name", ["supplier name"], "exact"),
      ("Supplier name", ["supplier"], "word"),
      ("Leverantörsnamn", ["leverantör"], "substring"),
      ("Bankgiro", ["iban"], None),
    ],
  )
  def test_grades_exact_word_and_substring(self, header: str, keywords: list[str], tier: str | None) -> None:
    assert match_tier(header, keywords) == tier

  @pytest.mark.parametrize(
    ("header", "keywords", "tier"),
    [
      # The substring hits that mis-mapped Visma exports (#2548).
      ("Privat", ["vat"], None),
      ("Corporate identity number", ["co"], None),
      ("Country", ["co"], None),
      ("C/O", ["c o"], "exact"),
      ("CO", ["co"], "exact"),
      ("VAT number", ["vat"], "word"),
    ],
  )
  def test_short_keywords_match_whole_words_only(self, header: str, keywords: list[str], tier: str | None) -> None:
    assert match_tier(header, keywords) == tier

  def test_finds_no_keyword_across_the_words_of_a_header(self) -> None:
    # Read as one run, it contained "epost" and became the e-mail column.
    assert match_tier("InvoicePostalCode", ["epost", "e post", "e-post"]) is None
    assert match_tier("InvoicePostalCode", ["postal code"]) == "word"

  @pytest.mark.parametrize(("header", "keyword"), [("KundNummer", "kundnummer"), ("Post nr", "postnr"), ("CustomerNumber", "customer number")])
  def test_matches_words_run_together_or_split_apart(self, header: str, keyword: str) -> None:
    assert match_tier(header, [keyword]) == "exact"

  @pytest.mark.parametrize(("header", "keyword"), [("E-postadress", "e post"), ("Fakturaadress 2", "adress 2")])
  def test_keeps_a_phrase_at_either_end_of_a_compound(self, header: str, keyword: str) -> None:
    assert match_tier(header, [keyword]) == "substring"


class TestFindColumn:
  def test_picks_the_best_graded_header(self) -> None:
    assert find_column_match(["Supplier number", "Supplier name"], ["supplier", "supplier name"], set()) == ColumnMatch(1, "exact")

  def test_gives_a_tie_to_the_leftmost(self) -> None:
    assert find_column_match(["Namn", "Name"], ["namn", "name"], set()) == ColumnMatch(0, "exact")

  def test_skips_record_numbers(self) -> None:
    taken: set[int] = set()
    assert find_column_match(["Kundnummer", "Postnr"], ["kund"], taken, reject=EXTERNAL_NUMBER_KEYWORDS) is None
    assert taken == set()

  def test_claims_the_column_it_matched(self) -> None:
    taken: set[int] = set()
    headers = ["Adress", "C/O"]
    assert [find_column(headers, keywords, taken) for keywords in (["adress"], ["c o", "co"], ["adress"])] == [0, 1, None]
