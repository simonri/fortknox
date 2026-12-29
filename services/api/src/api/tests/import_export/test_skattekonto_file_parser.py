"""Reading a skattekonto statement (port of src/lib/import/skattekonto-file/__tests__/parser.test.ts). The fixtures mirror
Skatteverket's 2026-08 export and the retired .skv shape, with the names and amounts made up."""

from typing import Any

import pytest
from api.sie.skattekonto_file.parser import detect_skattekonto_file, parse_skattekonto_file

MODERN_CSV = "\r\n".join(
  [
    '"Testbolaget AB";"556677-8899";""',
    '"";"";""',
    '"";"Ingående saldo 2026-05-03";"-500"',
    '"2026-06-06";"Kostnadsränta";"-10"',
    '"2026-07-04";"Kostnadsränta";"-5"',
    '"2026-07-11";"Inbetalning bokförd 260710";"24 000"',
    '"2026-07-13";"Arbetsgivaravgift juni 2026";"-15 000"',
    '"2026-07-13";"Avdragen skatt juni 2026";"-9 000"',
    '"2026-07-23";"Inbetalning bokförd 260722";"600"',
    '"2026-07-28";"Inbetalning bokförd 260727";"35 000"',
    '"2026-08-01";"Kostnadsränta";"-5"',
    '"2026-08-01";"Intäktsränta";"7"',
    '"";"Utgående saldo 2026-08-01";"35 087"',
    "",
  ]
)
MODERN_FILENAME = "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv"
LEGACY_SKV = "\n".join(
  [
    "2024-01-12;Debiterad preliminärskatt;-8000;-8000",
    "2024-01-14;Inbetalning bokförd 240113;8000;0",
    "2024-02-12;Debiterad preliminärskatt;-8000;-8000",
    "2024-02-13;Intäktsränta;12;-7988",
  ]
)
SEB_BANK_CSV = "\n".join(
  [
    "Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo",
    "2024-01-15;2024-01-15;12345;SPOTIFY AB;-99,00;12345,67",
    "2024-01-14;2024-01-14;12346;HEMKÖP FRIDHEMSPLAN;-432,50;12444,67",
  ]
)
NORDEA_BANK_CSV = "\n".join(
  [
    "Datum,Transaktion,Kategori,Belopp,Saldo",
    '2024-01-15,SPOTIFY AB,,"-99,00","12 345,67"',
    '2024-01-14,ICA MAXI LINDHAGEN,,"-432,50","12 444,67"',
  ]
)
# One tax term is not enough to take a bank's file.
BANK_WITH_TAX_PAYMENT = "\n".join(
  ["2024-01-12;Betalning moms Skatteverket;-12000", "2024-01-15;SPOTIFY AB;-99", "2024-01-20;Kortköp ICA;-432", "2024-01-25;Swish Anna;-200"]
)


def _errors(result: Any) -> list[str]:
  return [issue["message"] for issue in result["issues"] if issue["severity"] == "error"]


@pytest.mark.parametrize(
  ("content", "filename", "detected"),
  [
    pytest.param(MODERN_CSV, "nedladdad-fil.csv", True, id="the modern export by content"),
    pytest.param("", MODERN_FILENAME, True, id="Skatteverket's export filename"),
    pytest.param(LEGACY_SKV, "skattekonto.skv", True, id=".skv by extension"),
    pytest.param(LEGACY_SKV, "export.csv", True, id="legacy content by vocabulary and row shape"),
    pytest.param(SEB_BANK_CSV, "kontoutdrag.csv", False, id="SEB"),
    pytest.param(NORDEA_BANK_CSV, "export.csv", False, id="Nordea"),
    pytest.param(BANK_WITH_TAX_PAYMENT, "bank.csv", False, id="a bank file that pays Skatteverket"),
    pytest.param("", "fil.csv", False, id="empty"),
  ],
)
def test_detects_a_statement_and_never_a_banks_file(content: str, filename: str, detected: bool) -> None:
  assert detect_skattekonto_file(content, filename) is detected


class TestModernExport:
  RESULT = parse_skattekonto_file(MODERN_CSV, MODERN_FILENAME)

  def test_parses_every_row(self) -> None:
    assert (len(self.RESULT["rows"]), self.RESULT["variant"]) == (9, "csv")
    assert self.RESULT["stats"] == {"total_rows": 9, "parsed_rows": 9, "skipped_rows": 0, "unreadable_amount_rows": 0}

  def test_reads_the_company_from_the_header(self) -> None:
    assert (self.RESULT["company_name"], self.RESULT["org_number"]) == ("Testbolaget AB", "556677-8899")

  def test_the_saldo_rows_are_no_rows(self) -> None:
    assert (self.RESULT["opening_saldo"], self.RESULT["closing_saldo"]) == (-500, 35087)
    assert not any("saldo" in row["transaktionstext"].lower() for row in self.RESULT["rows"])

  def test_reads_spaced_thousands_and_skatteverkets_signs(self) -> None:
    amounts = {row["transaktionstext"]: row["belopp"] for row in self.RESULT["rows"]}
    assert (amounts["Inbetalning bokförd 260710"], amounts["Arbetsgivaravgift juni 2026"]) == (24000, -15000)

  def test_sums(self) -> None:
    assert (self.RESULT["sum_valid"], self.RESULT["events_sum"], self.RESULT["sum_difference"]) == (True, 35087, 0)
    assert _errors(self.RESULT) == []

  def test_answers_the_date_range(self) -> None:
    assert (self.RESULT["date_from"], self.RESULT["date_to"]) == ("2026-06-06", "2026-08-01")


class TestLegacySkv:
  RESULT = parse_skattekonto_file(LEGACY_SKV, "skattekonto.skv")

  def test_parses_unquoted_rows_and_ignores_the_running_saldo(self) -> None:
    assert (self.RESULT["variant"], len(self.RESULT["rows"])) == ("skv", 4)
    first = self.RESULT["rows"][0]
    assert (first["transaktionsdatum"], first["transaktionstext"], first["belopp"]) == ("2024-01-12", "Debiterad preliminärskatt", -8000)

  def test_has_no_company_and_no_sum_to_check(self) -> None:
    assert (self.RESULT["org_number"], self.RESULT["company_name"], self.RESULT["sum_valid"]) == (None, None, None)


class TestRobustness:
  @pytest.mark.parametrize(
    ("whole", "damaged"),
    [('"";"Utgående saldo 2026-08-01";"35 087"\r\n', ""), ('"35 087"', '"trasigt"')],
    ids=["the closing saldo is missing", "the closing saldo is unreadable"],
  )
  def test_fails_a_statement_without_a_closing_saldo(self, whole: str, damaged: str) -> None:
    result = parse_skattekonto_file(MODERN_CSV.replace(whole, damaged), MODERN_FILENAME)
    assert result["sum_valid"] is False
    assert _errors(result)

  def test_reports_the_gap_of_a_statement_that_does_not_sum(self) -> None:
    result = parse_skattekonto_file(MODERN_CSV.replace('"2026-07-28";"Inbetalning bokförd 260727";"35 000"\r\n', ""), MODERN_FILENAME)
    assert (result["sum_valid"], result["events_sum"], result["sum_difference"], len(result["rows"])) == (False, 87, 35000, 8)
    assert _errors(result)

  def test_counts_dated_rows_with_unreadable_amounts_as_missing_from_the_sum(self) -> None:
    result = parse_skattekonto_file(MODERN_CSV.replace('"35 000"', '"trasigt"'), MODERN_FILENAME)
    assert (result["sum_valid"], result["stats"]["unreadable_amount_rows"], result["stats"]["skipped_rows"]) == (False, 1, 1)
    assert "oläsbart belopp" in _errors(result)[0]

  def test_reads_a_typographic_minus_and_a_plus(self) -> None:
    content = '"2026-06-06";"Kostnadsränta";"\u221210"\n"2026-06-07";"Kostnadsränta";"\u201310"\n"2026-07-11";"Inbetalning bokförd 260710";"+24 000"'
    result = parse_skattekonto_file(content, "export.csv")
    assert ([row["belopp"] for row in result["rows"]], result["stats"]["skipped_rows"]) == ([-10, -10, 24000], 0)

  def test_reads_the_saldo_from_a_running_saldo_column(self) -> None:
    content = "\r\n".join(
      [
        '"Testbolaget AB";"556677-8899";"";""',
        '"";"Ingående saldo 2026-05-03";"";"-500"',
        '"2026-06-06";"Kostnadsränta";"-10";"-510"',
        '"2026-07-11";"Inbetalning bokförd 260710";"24 000";"23 490"',
        '"";"Utgående saldo 2026-08-01";"";"23 490"',
      ]
    )
    result = parse_skattekonto_file(content, "export.csv")
    assert (result["opening_saldo"], result["closing_saldo"], result["sum_valid"]) == (-500, 23490, True)
    assert [row["belopp"] for row in result["rows"]] == [-10, 24000]

  def test_checks_several_sections_from_the_first_opening_to_the_last_closing(self) -> None:
    content = "\r\n".join(
      [
        '"Testbolaget AB";"556677-8899";""',
        '"";"Ingående saldo 2025-01-01";"100"',
        '"2025-03-12";"Debiterad preliminärskatt";"-8 000"',
        '"2025-03-14";"Inbetalning bokförd 250313";"8 000"',
        '"";"Utgående saldo 2025-12-31";"100"',
        '"";"Ingående saldo 2026-01-01";"100"',
        '"2026-02-12";"Debiterad preliminärskatt";"-9 000"',
        '"2026-02-13";"Inbetalning bokförd 260212";"9 500"',
        '"";"Utgående saldo 2026-08-01";"600"',
      ]
    )
    result = parse_skattekonto_file(content, "export.csv")
    assert (result["opening_saldo"], result["closing_saldo"], len(result["rows"]), result["sum_valid"]) == (100, 600, 4, True)

  def test_orders_the_saldo_rows_by_date_when_the_newest_is_first(self) -> None:
    content = "\r\n".join(
      [
        '"";"Utgående saldo 2026-08-01";"600"',
        '"2026-02-13";"Inbetalning bokförd 260212";"9 500"',
        '"2026-02-12";"Debiterad preliminärskatt";"-9 000"',
        '"";"Ingående saldo 2026-01-01";"100"',
        '"";"Utgående saldo 2025-12-31";"100"',
        '"2025-03-14";"Inbetalning bokförd 250313";"8 000"',
        '"2025-03-12";"Debiterad preliminärskatt";"-8 000"',
        '"";"Ingående saldo 2025-01-01";"100"',
      ]
    )
    result = parse_skattekonto_file(content, "export.csv")
    assert (result["opening_saldo"], result["closing_saldo"], result["sum_valid"]) == (100, 600, True)

  def test_skips_malformed_rows_with_warnings(self) -> None:
    content = '"2026-06-06";"Kostnadsränta";"-10"\n"inte-ett-datum";"Trasig rad";"-5"\n"2026-06-07";"";"-5"\n"2026-06-08";"Kostnadsränta";"abc"'
    result = parse_skattekonto_file(content, "export.csv")
    assert (len(result["rows"]), result["stats"]["skipped_rows"]) == (1, 3)
    assert [issue["severity"] for issue in result["issues"]] == ["warning"] * 3

  def test_keeps_identical_rows_and_says_so(self) -> None:
    result = parse_skattekonto_file("\n".join(['"2026-06-06";"Kostnadsränta";"-10"'] * 2), "export.csv")
    assert (len(result["rows"]), [issue["severity"] for issue in result["issues"]]) == (2, ["info"])

  def test_strips_a_byte_order_mark(self) -> None:
    result = parse_skattekonto_file("\ufeff" + MODERN_CSV, MODERN_FILENAME)
    assert (result["org_number"], len(result["rows"])) == ("556677-8899", 9)

  def test_reads_an_empty_file_as_no_rows(self) -> None:
    result = parse_skattekonto_file("", "export.csv")
    assert (result["rows"], result["sum_valid"]) == ([], None)

  def test_a_dated_saldo_row_is_no_row(self) -> None:
    content = "2024-01-01;Ingående saldo;0;0\n2024-01-12;Debiterad preliminärskatt;-8000;-8000\n2024-01-31;Utgående saldo;-8000;-8000"
    result = parse_skattekonto_file(content, "skattekonto.skv")
    assert (len(result["rows"]), result["opening_saldo"], result["closing_saldo"], result["sum_valid"]) == (1, 0, -8000, True)
