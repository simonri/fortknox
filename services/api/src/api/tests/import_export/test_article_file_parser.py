"""Article register files (port of src/lib/import/articles/__tests__/parser.test.ts, parser-gron-teknik.test.ts and
column-detector.test.ts)."""

from decimal import Decimal
from typing import Any

from api.sie.articles.column_detector import detect_article_columns
from api.sie.articles.parser import parse_articles_file
from api.sie.articles.types import ParsedArticlesFile
from api.tests.import_export.workbooks import xlsx


def _parse(*rows: list[str]) -> ParsedArticlesFile:
  return parse_articles_file(xlsx(rows, "Artiklar"), "artiklar.xlsx")


def _column(result: ParsedArticlesFile, *keys: str) -> list[Any]:
  return [row[keys[0]] if len(keys) == 1 else tuple(row[key] for key in keys) for row in map(dict, result["rows"])]


def _notice(code: str, severity: str = "notice", **params: Any) -> dict[str, Any]:
  return {"code": code, "severity": severity, "params": params}


class TestDetectArticleColumns:
  def test_a_rich_swedish_header_at_high_confidence(self) -> None:
    columns = detect_article_columns(["Artikelnummer", "Benämning", "Typ", "Enhet", "Pris", "Moms", "Försäljningskonto"])
    named = ("article_number_col", "name_col", "type_col", "unit_col", "price_col", "vat_rate_col", "revenue_account_col")
    assert [columns.get(key) for key in named] == [0, 1, 2, 3, 4, 5, 6]
    assert columns["confidence"] >= 0.8

  def test_keeps_price_vat_and_account_in_distinct_columns(self) -> None:
    columns = detect_article_columns(["Benämning", "Pris exkl moms", "Moms %", "Försäljningskonto"])
    assert (columns["price_col"], columns["vat_rate_col"], columns["revenue_account_col"]) == (1, 2, 3)

  def test_does_not_read_fortnox_momskod_as_the_article_number(self) -> None:
    columns = detect_article_columns(["Benämning", "Momskod"])
    assert (columns["vat_rate_col"], columns["article_number_col"]) == (1, None)

  def test_claims_ean_before_the_article_number(self) -> None:
    columns = detect_article_columns(["Benämning", "EAN-nummer", "Artikelnummer"])
    assert (columns["ean_col"], columns["article_number_col"]) == (1, 2)

  def test_finds_the_english_name_apart_from_the_name(self) -> None:
    columns = detect_article_columns(["Benämning", "Benämning engelska"])
    assert (columns["name_col"], columns["name_en_col"]) == (0, 1)

  def test_fortnox_headers(self) -> None:
    columns = detect_article_columns(["Artikelnr", "Benämning", "Försäljningspris", "Inköpspris", "Momskod", "Enhet"])
    assert (columns["article_number_col"], columns["price_col"], columns["cost_price_col"], columns["vat_rate_col"]) == (0, 2, 3, 4)

  def test_a_name_alone_is_low_confidence(self) -> None:
    columns = detect_article_columns(["Benämning"])
    assert columns["name_col"] == 0
    assert columns["confidence"] < 0.8


class TestParseArticlesFile:
  def test_reads_a_swedish_register(self) -> None:
    result = _parse(
      ["Benämning", "Artikelnummer", "Pris", "Moms", "Enhet", "Typ"],
      ["Konsulttimme", "A-100", "950", "25", "tim", "tjänst"],
      ["Skruv", "A-200", "2,50", "25", "st", "vara"],
    )
    assert result["total_rows"] == 2
    assert _column(result, "name", "article_number", "price_excl_vat", "vat_rate", "vat_rate_adjusted", "unit", "type", "is_valid") == [
      ("Konsulttimme", "A-100", 950, 25, False, "tim", "tjanst", True),
      ("Skruv", "A-200", Decimal("2.5"), 25, False, "st", "vara", True),
    ]

  def test_reads_a_fortnox_export(self) -> None:
    result = _parse(
      ["Artikelnummer", "Benämning", "Försäljningspris", "Momskod", "Försäljningskonto", "Enhet"], ["100", "Webdesign", "1 200", "25", "3001", "st"]
    )
    assert _column(result, "article_number", "name", "price_excl_vat", "vat_rate", "revenue_account") == [("100", "Webdesign", 1200, 25, "3001")]

  def test_reads_swedish_decimals(self) -> None:
    result = _parse(["Benämning", "Pris"], ["A", "1 234,56"], ["B", "1.234,50"], ["C", "500"])
    assert _column(result, "price_excl_vat") == [Decimal("1234.56"), Decimal("1234.5"), 500]

  def test_takes_the_nearest_vat_rate_and_says_so(self) -> None:
    result = _parse(["Benämning", "Moms"], ["A", "25%"], ["B", "7"], ["C", ""], ["D", "0,25"])
    assert _column(result, "vat_rate", "vat_rate_adjusted") == [(25, False), (6, True), (25, False), (25, False)]
    assert result["warnings"] == ["1 rad hade en momssats som avrundades till närmaste giltiga (0/6/12/25 %)."]

  def test_reads_a_momskod_as_25_and_says_so(self) -> None:
    result = _parse(["Benämning", "Momskod"], ["A", "MP1"])
    assert _column(result, "vat_rate", "vat_rate_adjusted") == [(25, True)]
    assert "moms" in result["warnings"][0]

  def test_an_article_is_a_service_unless_named_as_goods(self) -> None:
    assert _column(_parse(["Benämning", "Typ"], ["A", "Produkt"], ["B", "service"], ["C", ""]), "type") == ["vara", "tjanst", "tjanst"]

  def test_the_unit_is_st_when_none_is_given(self) -> None:
    assert _column(_parse(["Benämning"], ["A"]), "unit") == ["st"]

  def test_keeps_accounts_of_classes_1_to_3_and_drops_the_rest(self) -> None:
    result = _parse(["Benämning", "Försäljningskonto"], ["A", "3001"], ["B", "1930"], ["C", "4000"])
    assert _column(result, "revenue_account") == ["3001", "1930", None]
    assert result["warnings"] == ["1 rad hade ett ogiltigt bokföringskonto (måste vara klass 1-3) som ignorerades."]

  def test_a_blank_cost_price_is_none_and_not_0(self) -> None:
    assert _column(_parse(["Benämning", "Inköpspris"], ["A", ""], ["B", "100"]), "cost_price") == [None, 100]

  def test_warns_when_the_price_column_looks_to_include_vat(self) -> None:
    result = _parse(["Benämning", "Pris inkl moms"], ["A", "125"])
    assert any("inkl" in warning for warning in result["warnings"])

  def test_skips_a_row_without_a_name_and_keeps_the_row_numbers(self) -> None:
    result = _parse(["Benämning"], ["A"], [""], ["C"])
    assert result["total_rows"] == 2
    assert _column(result, "name", "row_index") == [("A", 2), ("C", 4)]

  def test_a_negative_price_is_invalid(self) -> None:
    [row] = _parse(["Benämning", "Pris"], ["A", "-50"])["rows"]
    assert (row["is_valid"], row["validation_errors"]) == (False, ["Priset kan inte vara negativt"])

  def test_warns_when_there_are_no_rows(self) -> None:
    result = _parse(["Benämning"])
    assert (result["total_rows"], result["warnings"]) == (0, ["Filen innehåller för få rader."])

  def test_keeps_swedish_letters_of_a_utf_8_csv(self) -> None:
    result = parse_articles_file("Benämning,Enhet\nMöbel,st\nKärra,st\n".encode(), "artiklar.csv")
    assert _column(result, "name") == ["Möbel", "Kärra"]


class TestCurrency:
  def test_reads_and_normalizes_valuta(self) -> None:
    result = _parse(["Benämning", "Försäljningspris", "Valuta"], ["EU-konsulting", "950", "eur"], ["Svensk tjänst", "500", "SEK"], ["Utan valuta", "100", ""])
    assert result["detected_columns"].get("currency_col") == 2
    # A blank cell is not specified: the execute route imports it as SEK.
    assert _column(result, "currency") == ["EUR", "SEK", None]
    assert result["warnings"] == []

  def test_drops_a_malformed_code_with_a_warning(self) -> None:
    result = _parse(["Benämning", "Pris", "Valuta"], ["A", "100", "EURO"], ["B", "200", "EUR"])
    assert _column(result, "currency") == [None, "EUR"]
    assert any("valutakod" in warning for warning in result["warnings"])

  def test_does_not_take_the_price_or_vat_column(self) -> None:
    result = _parse(["Benämning", "Valuta", "Försäljningspris", "Moms %"], ["A", "EUR", "100", "25"])
    assert result["detected_columns"].get("currency_col") == 1
    assert _column(result, "price_excl_vat", "vat_rate") == [(100, 25)]


class TestHousework:
  def test_normalizes_work_types_and_bare_kinds_and_drops_yes_no_values(self) -> None:
    result = _parse(["Benämning", "Pris", "Husarbete"], ["Städning", "450", "stad"], ["Fönsterputs", "500", "RUT"], ["Bygg", "600", "1"], ["Skruv", "2", "0"])
    assert result["detected_columns"]["housework_type_col"] == 2
    assert _column(result, "housework_type") == ["STAD", "RUT", None, None]
    assert any("2 rader hade ett ROT/RUT-värde" in warning for warning in result["warnings"])

  def test_drops_rot_and_rut_on_goods_and_counts_them_apart(self) -> None:
    result = _parse(
      ["Benämning", "Pris", "Typ", "Husarbete"],
      ["Montering", "650", "tjänst", "VVS"],
      ["Kakel", "400", "vara", "ROT"],
      ["Blandare", "1900", "vara", "VVS"],
      ["Kabel", "20", "vara", ""],
      ["Skruv", "2", "vara", "1"],
    )
    assert _column(result, "name", "type", "housework_type") == [
      ("Montering", "tjanst", "VVS"),
      ("Kakel", "vara", None),
      ("Blandare", "vara", None),
      ("Kabel", "vara", None),
      ("Skruv", "vara", None),
    ]
    not_a_type, on_goods = result["warnings"]
    assert not_a_type.startswith("1 rad hade ett ROT/RUT-värde som inte är en arbetstyp")
    assert on_goods.startswith("2 varor hade ett ROT/RUT-värde som ignorerades")
    assert result["notices"] == [_notice("articles_housework_dropped", count=1), _notice("articles_housework_on_goods_dropped", count=2)]

  def test_keeps_them_without_a_type_column(self) -> None:
    result = _parse(["Benämning", "Pris", "Husarbete"], ["Takläggning", "700", "BYGG"])
    assert _column(result, "type", "housework_type") == [("tjanst", "BYGG")]
    assert result["notices"] == []

  def test_keeps_an_installation_type_on_goods_and_still_drops_rot(self) -> None:
    """Grön teknik covers material too."""
    result = _parse(
      ["Benämning", "Pris", "Typ", "Husarbete"],
      ["Solpanel 430 W", "2400", "vara", "installation_solceller"],
      ["Laddbox", "9000", "vara", "INSTALLATION_LADDPUNKT"],
      ["Montage batteri", "750", "tjänst", "INSTALLATION_LAGRING"],
      ["Kakel", "400", "vara", "BYGG"],
    )
    assert _column(result, "name", "type", "housework_type") == [
      ("Solpanel 430 W", "vara", "INSTALLATION_SOLCELLER"),
      ("Laddbox", "vara", "INSTALLATION_LADDPUNKT"),
      ("Montage batteri", "tjanst", "INSTALLATION_LAGRING"),
      ("Kakel", "vara", None),
    ]
    assert result["notices"] == [_notice("articles_housework_on_goods_dropped", count=1)]


def test_every_warning_has_its_structured_notice() -> None:
  result = _parse(["Benämning", "Pris inkl. moms", "Moms", "Valuta"], ["Konsulttimme", "1187,50", "25", "EURO"], ["Fika", "30", "13", "SEK"])
  # The price column that includes VAT is the one the person must act on.
  assert result["notices"] == [
    _notice("articles_price_incl_vat", "action", header="Pris inkl. moms"),
    _notice("articles_vat_rounded", count=1),
    _notice("articles_currency_dropped", count=1),
  ]
  assert len(result["warnings"]) == 3
