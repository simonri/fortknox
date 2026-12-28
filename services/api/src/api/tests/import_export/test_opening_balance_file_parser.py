"""Opening balance files (port of src/lib/import/opening-balance/__tests__/column-detector.test.ts and parser.test.ts). The
TS mocked the BAS chart; here the real one is read."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.money import Number
from api.sie.opening_balance.column_detector import detect_columns
from api.sie.opening_balance.parser import parse_amount, parse_opening_balance_file
from api.sie.opening_balance.types import OpeningBalanceParseResult
from api.tests.import_export.workbooks import xlsx

HEADERS = ("Kontonr", "Debet", "Kredit")


def _parse(*rows: Sequence[Any], headers: Sequence[str] = HEADERS) -> OpeningBalanceParseResult:
  return parse_opening_balance_file(xlsx([headers, *rows], "Balans"), "test.xlsx")


def _amounts(result: OpeningBalanceParseResult) -> dict[str, tuple[Decimal, Decimal]]:
  amounts = {row["account_number"]: (row["debit_amount"], row["credit_amount"]) for row in result["rows"]}
  assert len(amounts) == len(result["rows"])
  return amounts


class TestDetectColumns:
  @pytest.mark.parametrize(
    ("headers", "rows", "expected"),
    [
      (
        ["Kontonr", "Kontonamn", "Debet", "Kredit"],
        [["1930", "Företagskonto", "50000", "0"], ["2440", "Leverantörsskulder", "0", "15000"]],
        {"account_number_col": 0, "account_name_col": 1, "layout": "debit_credit", "debit_col": 2, "credit_col": 3},
      ),
      (
        ["Konto", "Namn", "Saldo"],
        [["1930", "Företagskonto", "50000"], ["2440", "Leverantörsskulder", "-15000"]],
        {"account_number_col": 0, "layout": "net", "balance_col": 2},
      ),
      (
        ["Account Number", "Account Name", "Debit", "Credit"],
        [["1930", "Business account", "50000", "0"]],
        {"account_number_col": 0, "account_name_col": 1, "layout": "debit_credit"},
      ),
      (["Konto", "IB", "UB"], [["1930", "50000", "55000"]], {"account_number_col": 0, "layout": "net", "balance_col": 1}),
      (["Kontonr", "Debet", "Kredit"], [], {"account_number_col": 0, "layout": "debit_credit"}),
    ],
  )
  def test_reads_the_headers(self, headers: list[str], rows: list[list[str]], expected: dict[str, Any]) -> None:
    detected = detect_columns(headers, rows)
    assert {key: value for key, value in detected.items() if key in expected} == expected
    assert detected["confidence"] >= 0.8

  def test_reads_what_the_columns_hold_when_no_header_says(self) -> None:
    rows = [["1930", "Something", "50000"], ["2440", "Other", "15000"], ["1510", "Third", "8000"]]
    detected = detect_columns(["Col A", "Col B", "Col C"], rows)
    assert (detected["account_number_col"], detected["balance_col"]) == (0, 2)

  def test_is_not_confident_when_nothing_is_found(self) -> None:
    assert detect_columns(["X", "Y", "Z"], [["abc", "def", "ghi"]])["confidence"] < 0.5


class TestParseAmount:
  @pytest.mark.parametrize(
    ("cell", "amount"),
    [
      (50000, "50000"),
      (123.456, "123.46"),
      (0.1 + 0.2, "0.3"),
      ("50 000,00", "50000"),
      ("1 234,56", "1234.56"),
      ("50.000,00", "50000"),
      ("50000", "50000"),
      ("-15000", "-15000"),
      (None, "0"),
      ("", "0"),
      ("-", "0"),
    ],
  )
  def test_reads_an_amount(self, cell: Number | None, amount: str) -> None:
    assert parse_amount(cell) == Decimal(amount)


class TestParseOpeningBalanceFile:
  def test_reads_a_simple_workbook(self) -> None:
    result = _parse(
      ["1930", "Företagskonto", 50000, 0],
      ["2440", "Leverantörsskulder", 0, 15000],
      ["1510", "Kundfordringar", 10000, 0],
      ["2099", "Årets resultat", 0, 45000],
      headers=["Kontonr", "Kontonamn", "Debet", "Kredit"],
    )
    assert (result["filename"], result["sheet_name"]) == ("test.xlsx", "Balans")
    assert (result["total_debit"], result["total_credit"], result["is_balanced"]) == (60000, 60000, True)
    assert _amounts(result) == {"1930": (50000, 0), "2440": (0, 15000), "1510": (10000, 0), "2099": (0, 45000)}
    assert result["rows"][0]["bas_match"]

  def test_reads_a_net_balance(self) -> None:
    assert _amounts(_parse(["1930", 50000], ["2440", -15000], headers=["Konto", "Saldo"])) == {"1930": (50000, 0), "2440": (0, 15000)}

  def test_warns_about_a_result_account(self) -> None:
    [_, revenue] = _parse(["1930", 50000, 0], ["3001", 0, 50000])["rows"]
    assert (revenue["account_number"], revenue["is_valid"]) == ("3001", False)
    assert "resultatkonto" in revenue["validation_errors"][0]

  def test_sums_the_rows_of_one_account(self) -> None:
    result = _parse(["1930", 30000, 0], ["1930", 20000, 0], ["2099", 0, 50000])
    assert _amounts(result) == {"1930": (50000, 0), "2099": (0, 50000)}
    assert any("1930" in warning for warning in result["warnings"])
    assert {"code": "ob_duplicate_account", "severity": "notice", "params": {"account": "1930"}} in result["notices"]

  def test_keeps_the_errors_of_every_summed_row(self) -> None:
    merged = _parse(["3001", 100, 0], ["3001", 200, 0], ["2099", 0, 300])["rows"][0]
    assert (merged["debit_amount"], ["resultatkonto" in error for error in merged["validation_errors"]]) == (300, [True])
    # An error only the second row has.
    merged = _parse(["3001", 100, 0], ["3001", 200, 50], ["2099", 0, 250])["rows"][0]
    assert (merged["debit_amount"], merged["credit_amount"], merged["is_valid"]) == (300, 50, False)
    assert ["resultatkonto" in error for error in merged["validation_errors"]] == [True, False]

  def test_sums_an_account_written_in_several_ways(self) -> None:
    result = _parse(["1930", 10000, 0], ["\u00a01930\u00a0", 20000, 0], ["1.930", 30000, 0], ["2099", 0, 60000])
    assert _amounts(result) == {"1930": (60000, 0), "2099": (0, 60000)}

  def test_leaves_out_the_rows_without_an_amount(self) -> None:
    assert _amounts(_parse(["1930", 50000, 0], ["1510", 0, 0], ["2099", 0, 50000])) == {"1930": (50000, 0), "2099": (0, 50000)}

  def test_says_when_the_balances_do_not_balance(self) -> None:
    result = _parse(["1930", 50000, 0], ["2099", 0, 40000])
    assert (result["is_balanced"], result["total_debit"], result["total_credit"]) == (False, 50000, 40000)

  def test_judges_the_rows_on_what_they_book_each_in_whole_ore(self) -> None:
    result = _parse(["1930", 100, 0], ["2099", 0, 100.0075])
    assert (result["is_balanced"], result["total_debit"], result["total_credit"]) == (False, 100, Decimal("100.01"))


class TestBankStatementDetection:
  @pytest.mark.parametrize(
    ("filename", "lines", "bank"),
    [
      (
        "kontoutdrag.csv",
        [
          "Radnr,Clnr,Kontonr,Produkt,Valuta,Bokfdag,Transdag,Valutadag,Referens,Text,Belopp,Saldo",
          "1,8385-9,9350000000,Företagskonto,SEK,2026-05-02,2026-05-02,2026-05-02,Hyra maj,Bg-bet. via internet,-12000.00,54321.00",
          "2,8385-9,9350000000,Företagskonto,SEK,2026-05-03,2026-05-03,2026-05-03,Kundbetalning,Insättning,25000.00,79321.00",
        ],
        "Swedbank",
      ),
      (
        "export.csv",
        [
          "Bokföringsdatum;Valutadatum;Verifikationsnummer;Text;Belopp;Saldo",
          "2026-05-02;2026-05-02;5501234567;Hyra maj;-12000,00;54321,00",
          "2026-05-03;2026-05-03;5501234568;Kundbetalning;25000,00;79321,00",
        ],
        "SEB",
      ),
      ("annat.csv", ["Namn,Stad,Antal", "Alfa,Göteborg,3", "Beta,Malmö,7"], None),
    ],
  )
  def test_names_the_bank_of_a_file_without_account_rows(self, filename: str, lines: list[str], bank: str | None) -> None:
    result = parse_opening_balance_file("\n".join(lines).encode(), filename)
    assert (result["rows"], result["detected_bank_format"]) == ([], bank)

  def test_names_no_bank_for_an_opening_balance(self) -> None:
    csv = "Kontonr,Kontonamn,Debet,Kredit\n1930,Företagskonto,50000,0\n2099,Årets resultat,0,50000"
    result = parse_opening_balance_file(csv.encode(), "ib.csv")
    assert (len(result["rows"]), result["detected_bank_format"]) == (2, None)
