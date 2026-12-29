"""Port of src/lib/import/__tests__/sie-parser.test.ts: what the SIE parser reads and says. Its encoding cases are in
test_sie_encoding.py, those of validateSIEFile and getEffectiveOpeningBalances in test_sie_file_validation.py."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.sie.parser import parse_sie_file
from api.tests.import_export.sie_files import BALANCES, HEAD, OMITTED_NUMBERS, SIE4, UNBALANCED, VOUCHERS, sie

MINIMAL = sie(
  "#FLAGGA 0",
  "#SIETYP 4",
  '#PROGRAM "TestProg" "1.0"',
  "#FORMAT PC8",
  "#GEN 20240101",
  '#FNAMN "Test AB"',
  "#ORGNR 5566778899",
  "#VALUTA SEK",
  "#RAR 0 20240101 20241231",
  '#KONTO 1510 "Kundfordringar"',
  '#KONTO 1930 "Företagskonto"',
  '#KONTO 3001 "Försäljning varor 25%"',
)


def voucher(*records: str, head: str = '#VER A 1 20240115 "Test"') -> str:
  return sie(*HEAD, head, "{", *records, "}")


def amounts(lines: list[dict[str, Any]]) -> list[tuple[str, Decimal]]:
  return [(line["account"], line["amount"]) for line in lines]


def said(parsed: dict[str, Any], severity: str | None = None, tag: str | None = None) -> list[str]:
  return [i["message"] for i in parsed["issues"] if severity in (None, i["severity"]) and tag in (None, i.get("tag"))]


def numbers(parsed: dict[str, Any]) -> list[str]:
  return [account["number"] for account in parsed["accounts"]]


class TestHeader:
  def test_reads_the_header_records(self) -> None:
    header = parse_sie_file(MINIMAL)["header"]
    assert (header["sieType"], header["companyName"], header["orgNumber"], header["currency"]) == (4, "Test AB", "5566778899", "SEK")
    assert (header["program"], header["programVersion"], header["generatedDate"]) == ("TestProg", "1.0", "2024-01-01")
    assert header["fiscalYears"] == [{"yearIndex": 0, "start": "2024-01-01", "end": "2024-12-31"}]

  def test_the_currency_is_sek_when_the_file_names_none(self) -> None:
    assert parse_sie_file(sie(*HEAD))["header"]["currency"] == "SEK"

  def test_reads_sie_type_1(self) -> None:
    assert parse_sie_file(sie("#FLAGGA 0", "#SIETYP 1", "#IB 0 1510 50000.00"))["header"]["sieType"] == 1


class TestAccounts:
  def test_reads_number_and_name(self) -> None:
    accounts = parse_sie_file(MINIMAL)["accounts"]
    assert len(accounts) == 3
    assert accounts[:2] == [{"number": "1510", "name": "Kundfordringar"}, {"number": "1930", "name": "Företagskonto"}]

  def test_reads_sru_codes_onto_accounts(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, '#KONTO 1510 "Kundfordringar"', "#SRU 1510 7251", '#KONTO 3001 "Försäljning"', "#SRU 3001 7410"))
    assert {a["number"]: a["sruCode"] for a in parsed["accounts"]} == {"1510": "7251", "3001": "7410"}

  def test_a_later_sru_row_without_a_code_clears_the_earlier_one(self) -> None:
    [account] = parse_sie_file(sie(*HEAD, '#KONTO 1930 "Företagskonto"', "#SRU 1930 7281", "#SRU 1930"))["accounts"]
    assert "sruCode" not in account

  def test_adds_the_accounts_records_name_and_no_konto_defines(self) -> None:
    parsed = parse_sie_file(voucher("#TRANS 1510 {} 10000.00", "#TRANS 3001 {} -10000.00").replace("#VER", '#KONTO 1510 "Kundfordringar"\n#VER', 1))
    assert parsed["accounts"] == [{"number": "1510", "name": "Kundfordringar"}, {"number": "3001", "name": ""}]
    balances = parse_sie_file(
      sie(*HEAD, '#KONTO 1510 "Kundfordringar"', "#IB 0 1510 50000.00", "#IB 0 2440 -50000.00", "#UB 0 1930 100000.00", "#RES 0 3001 -50000.00")
    )
    assert sorted(numbers(balances)) == ["1510", "1930", "2440", "3001"]

  def test_does_not_repeat_an_account_konto_defines(self) -> None:
    assert sorted(numbers(parse_sie_file(VOUCHERS))) == ["1510", "1930", "2611", "3001"]


class TestBalances:
  def test_reads_opening_and_closing_balances(self) -> None:
    parsed = parse_sie_file(BALANCES)
    assert parsed["openingBalances"] == [
      {"yearIndex": 0, "account": "1510", "amount": Decimal(50000)},
      {"yearIndex": 0, "account": "1930", "amount": Decimal(100000)},
      {"yearIndex": 0, "account": "2440", "amount": Decimal(-150000)},
    ]
    assert amounts(parsed["closingBalances"]) == [("1510", 75000), ("1930", 125000), ("2440", -200000)]
    assert (said(parsed, "warning", "IB"), said(parsed, "warning", "VER")) == ([], [])


class TestVouchers:
  def test_reads_series_number_date_text_and_lines(self) -> None:
    first, second = parse_sie_file(VOUCHERS)["vouchers"]
    assert (first["series"], first["number"], first["date"], first["description"]) == ("A", 1, date(2024, 1, 15), "Faktura 1001")
    assert amounts(first["lines"]) == [("1510", 12500), ("3001", -10000), ("2611", -2500)]
    assert len(second["lines"]) == 2
    assert "corrections" not in first
    assert "corrections" not in second

  def test_unescapes_quotes_and_backslashes_as_the_export_writes_them(self) -> None:
    content = voucher("#TRANS 1930 {} 100.00", "#TRANS 3001 {} -100.00", head='#VER A 1 20240115 "Sökväg C:\\\\temp\\\\\\"fil\\""')
    assert parse_sie_file(content)["vouchers"][0]["description"] == 'Sökväg C:\\temp\\"fil"'

  def test_reads_quoted_fields(self) -> None:
    head = '#VER "A" "1" "20240115" "Faktura 1001"'
    parsed = parse_sie_file(voucher('#TRANS "1510" {} "12500.00"', '#TRANS "3001" {} "-10000.00"', '#TRANS "2611" {} "-2500.00"', head=head))
    [read] = parsed["vouchers"]
    assert (read["series"], read["number"], read["date"], read["description"]) == ("A", 1, date(2024, 1, 15), "Faktura 1001")
    assert amounts(read["lines"]) == [("1510", 12500), ("3001", -10000), ("2611", -2500)]
    assert said(parsed, "error") == []

  def test_the_series_may_be_empty(self) -> None:
    parsed = parse_sie_file(voucher("#TRANS 1930 {} 10000.00", "#TRANS 3001 {} -10000.00", head='#VER "" 1 20240115 "No series"'))
    [read] = parsed["vouchers"]
    assert (read["series"], read["number"], len(read["lines"]), said(parsed, "error")) == ("", 1, 2, [])

  def test_series_and_number_may_both_be_empty_and_the_number_is_marked_a_placeholder(self) -> None:
    """SIE4I: the receiving system assigns them (#2546)."""
    parsed = parse_sie_file(OMITTED_NUMBERS)
    first, second = parsed["vouchers"]
    assert (first["series"], first["numberOmitted"], first["date"], first["description"]) == ("", True, date(2024, 1, 15), "Dagsrapport")
    assert (second["numberOmitted"], second["date"], len(first["lines"])) == (True, date(2024, 1, 16), 2)
    assert said(parsed, "error") == []

  @pytest.mark.parametrize("head", ['#VER A "abc" 20240115 "Trasigt nummer"', '#VER A 1 20240431 "30 dagar"', '#VER A 1 20230229 "Inget skottår"'])
  def test_a_number_or_a_date_that_is_none_is_an_error(self, head: str) -> None:
    parsed = parse_sie_file(voucher("#TRANS 1930 {} 10000.00", "#TRANS 3001 {} -10000.00", head=head))
    assert parsed["vouchers"] == []
    assert any("Ogiltig verifikationsdefinition" in message for message in said(parsed, "error"))

  def test_accepts_the_leap_day(self) -> None:
    [read] = parse_sie_file(voucher("#TRANS 1930 {} 1.00", "#TRANS 3001 {} -1.00", head='#VER A 1 20240229 "Leap year"'))["vouchers"]
    assert read["date"] == date(2024, 2, 29)

  def test_the_brace_may_stand_on_the_line_of_the_voucher(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, '#VER A 1 20240115 "Inline brace" {', "#TRANS 1930 {} 10000.00", "#TRANS 3001 {} -10000.00", "}"))
    [read] = parsed["vouchers"]
    assert (read["series"], read["number"], len(read["lines"]), said(parsed, "error")) == ("A", 1, 2, [])

  def test_an_unbalanced_voucher_is_an_error(self) -> None:
    parsed = parse_sie_file(UNBALANCED)
    assert len(parsed["vouchers"]) == 1
    assert any("balanserar inte" in message for message in said(parsed, "error"))


class TestCorrectionHistory:
  """SIE 4B #BTRANS and #RTRANS (#2427): the final state is the #TRANS rows alone."""

  def test_books_trans_and_keeps_the_history_aside(self) -> None:
    parsed = parse_sie_file(
      voucher(
        '#BTRANS 5010 {} 1200.00 20240301 "Lokalhyra" 0 "EL"',
        '#RTRANS 6540 {} 1200.00 20240301 "IT-tjänster" 0 "EL"',
        '#TRANS 6540 {} 1200.00 20240301 "IT-tjänster"',
        "#TRANS 1930 {} -1200.00",
      )
    )
    [read] = parsed["vouchers"]
    assert amounts(read["lines"]) == [("6540", 1200), ("1930", -1200)]
    assert (said(parsed, "error"), parsed["stats"]["totalTransactionLines"]) == ([], 2)
    [struck], [added] = read["corrections"]["struck"], read["corrections"]["added"]
    assert (struck["account"], struck["amount"], struck["description"], struck["signature"]) == ("5010", 1200, "Lokalhyra", "EL")
    assert (added["account"], added["amount"], added["signature"]) == ("6540", 1200, "EL")

  def test_warns_of_an_added_line_without_its_identical_trans(self) -> None:
    parsed = parse_sie_file(voucher("#RTRANS 6540 {} 1200.00", "#TRANS 1930 {} -1200.00"))
    [read] = parsed["vouchers"]
    assert (len(read["lines"]), len(read["corrections"]["added"])) == (1, 1)
    [warning] = said(parsed, "warning", "RTRANS")
    assert "följs inte av en identisk #TRANS" in warning


class TestDimensions:
  def test_an_object_list_is_the_lines_dimensions(self) -> None:
    [read] = parse_sie_file(voucher('#TRANS 5010 {1 "Kontor"} 15000.00', "#TRANS 1930 {} -15000.00"))["vouchers"]
    assert amounts(read["lines"]) == [("5010", 15000), ("1930", -15000)]
    assert read["lines"][0]["dimensions"] == {"1": "Kontor"}
    assert "dimensions" not in read["lines"][1]

  def test_reads_several_pairs_with_quoted_codes_under_canonical_keys(self) -> None:
    [read] = parse_sie_file(voucher('#TRANS 5010 {"1" "KS 01" 06 "P001"} 15000.00', "#TRANS 1930 {} -15000.00"))["vouchers"]
    assert read["lines"][0]["dimensions"] == {"1": "KS 01", "6": "P001"}

  def test_warns_of_a_broken_object_list_and_keeps_the_line(self) -> None:
    parsed = parse_sie_file(voucher("#TRANS 5010 {6} 100.00", "#TRANS 1930 {} -100.00"))
    line = parsed["vouchers"][0]["lines"][0]
    assert (line["account"], line["amount"], "dimensions" in line) == ("5010", 100, False)
    assert any("objektlista" in message.lower() for message in said(parsed, "warning"))

  def test_reads_object_balances_and_tells_the_split_of_the_ib(self) -> None:
    """#3313."""
    objects = ['#DIM 6 "Projekt"', "#IB 0 1930 5000.00", '#OIB 0 1930 {6 "P001"} 5000.00', '#OUB 0 1930 {6 "P001"} 5000.00']
    parsed = parse_sie_file(sie(*HEAD, *objects, '#VER A 1 20240115 "Taggad"', "{", '#TRANS 5010 {6 "P001"} 100.00', "#TRANS 1930 {} -100.00", "}"))
    balance = {"yearIndex": 0, "account": "1930", "dimNo": "6", "code": "P001", "amount": Decimal(5000)}
    assert (parsed["objectOpeningBalances"], parsed["objectClosingBalances"]) == ([balance], [balance])
    infos = said(parsed, "info")
    assert not any("hoppades över" in message for message in infos)
    assert any(message.startswith("1 objektbalanser (#OIB) fördelar den ingående balansen per projekt") for message in infos)
    assert any("dimensionsdata" in message for message in infos)
    # The 1930 line of the voucher is untagged, so P001's #OUB matches its #OIB.
    assert said(parsed, tag="OUB") == []

  def test_says_nothing_of_dimensions_in_a_file_without(self) -> None:
    parsed = parse_sie_file(sie(*HEAD))
    assert (said(parsed, tag="DIM"), said(parsed, tag="OIB")) == ([], [])

  def test_reads_the_registry(self) -> None:
    declared = ['#DIM 1 "Kostnadsställe"', '#DIM 6 "Projekt"', '#UNDERDIM 2 "Kostnadsbärare" 1']
    objects = ['#OBJEKT 1 "KS01" "Butiken"', '#OBJEKT 6 "P001" "Villa Almgren"', '#OBJEKT 6 "P002" ""']
    parsed = parse_sie_file(sie(*HEAD, *declared, *objects))
    assert parsed["dimensions"] == [
      {"sieDimNo": 1, "name": "Kostnadsställe"},
      {"sieDimNo": 6, "name": "Projekt"},
      {"sieDimNo": 2, "name": "Kostnadsbärare", "parentSieDimNo": 1},
    ]
    assert parsed["dimensionValues"] == [
      {"sieDimNo": 1, "code": "KS01", "name": "Butiken"},
      {"sieDimNo": 6, "code": "P001", "name": "Villa Almgren"},
      {"sieDimNo": 6, "code": "P002", "name": "P002"},
    ]


class TestStatistics:
  def test_counts_records_and_names_the_year(self) -> None:
    stats = parse_sie_file(VOUCHERS)["stats"]
    assert (stats["totalVouchers"], stats["totalTransactionLines"]) == (2, 5)
    stats = parse_sie_file(MINIMAL)["stats"]
    assert (stats["totalAccounts"], stats["fiscalYearStart"], stats["fiscalYearEnd"]) == (3, "2024-01-01", "2024-12-31")

  def test_there_is_no_year_without_rar(self) -> None:
    stats = parse_sie_file(sie(*SIE4))["stats"]
    assert (stats["fiscalYearStart"], stats["fiscalYearEnd"]) == (None, None)


class TestAmounts:
  @pytest.mark.parametrize("amount", ["", '""', "not-a-number", "100abc", "Infinity", "1e999"])
  @pytest.mark.parametrize("tag", ["IB", "UB", "RES", "TRANS", "RTRANS", "BTRANS"])
  def test_a_record_without_a_usable_amount_is_left_out_and_never_zero(self, tag: str, amount: str) -> None:
    balance = tag in ("IB", "UB", "RES")
    content = f"#{tag} -1 1930 {amount}" if balance else f'#VER A 1 20240115 "Test"\n{{\n#{tag} 1930 {{}} {amount}\n}}'
    parsed = parse_sie_file(content)
    expected = {"severity": "warning", "code": "invalid_amount", "tag": tag, "account": "1930", **({"yearIndex": -1} if balance else {})}
    assert any(expected.items() <= issue.items() for issue in parsed["issues"])
    assert parsed["openingBalances"] + parsed["closingBalances"] + parsed["resultBalances"] == []
    assert [line for read in parsed["vouchers"] for line in read["lines"]] == []

  @pytest.mark.parametrize(("token", "amount"), [("0", "0"), ('"0"', "0"), ('"1234.50"', "1234.5"), ("1234,50", "1234.5"), ('"-1234,50"', "-1234.5")])
  def test_reads_every_supported_form(self, token: str, amount: str) -> None:
    trans = ['#VER A 1 20240115 "Test"', "{", f"#TRANS 1930 {{}} {token}", f"#TRANS 3001 {{}} {-Decimal(amount)}", "}"]
    parsed = parse_sie_file(sie(f"#IB 0 1930 {token}", f"#UB 0 1930 {token}", f"#RES 0 3001 {token}", *trans))
    assert [issue for issue in parsed["issues"] if issue.get("code") == "invalid_amount"] == []
    records = (parsed["openingBalances"][0], parsed["closingBalances"][0], parsed["resultBalances"][0], parsed["vouchers"][0]["lines"][0])
    assert [record["amount"] for record in records] == [Decimal(amount)] * 4

  @pytest.mark.parametrize(("tag", "read"), [("IB", "openingBalances"), ("UB", "closingBalances"), ("RES", "resultBalances")])
  def test_a_balance_without_an_amount_is_skipped_with_a_warning(self, tag: str, read: str) -> None:
    parsed = parse_sie_file(sie(*HEAD, f"#{tag} 0 1510"))
    assert parsed[read] == []
    assert any(f"Belopp saknas i #{tag}" in message for message in said(parsed, "warning"))

  def test_a_line_without_an_amount_is_skipped_with_a_warning(self) -> None:
    parsed = parse_sie_file(voucher("#TRANS 1930 {}"))
    assert [read["lines"] for read in parsed["vouchers"]] == [[]]
    assert any("Belopp saknas i #TRANS" in message for message in said(parsed, "warning"))

  def test_the_valid_records_beside_it_are_kept(self) -> None:
    assert amounts(parse_sie_file(sie(*HEAD, "#IB 0 1510", "#IB 0 1930 100000.00"))["openingBalances"]) == [("1930", 100000)]


class TestTabs:
  """Bollbok separates the fields with tabs, all but those of #RAR."""

  HEADER = ("#FLAGGA\t0", '#PROGRAM\t"Bollbok"\t2078', "#SIETYP\t4", '#ORGNR\t"950101-1234"', '#FNAMN\t"Erik Exempel "', "#KPTYP\tEUBAS97")
  YEAR_2025 = sie(
    *HEADER,
    "#RAR 0 20250101 20251231",
    '#GEN\t20260512\t""',
    '#KONTO\t1510\t"Kundfordringar"',
    "#KTYP\t1510\tT",
    '#KONTO\t1930\t"Företagskonto"',
    "#KTYP\t1930\tT",
    '#KONTO\t3001\t"Försäljning"',
    "#KTYP\t3001\tI",
    "#IB\t0\t1510\t50000.00",
    "#IB\t0\t1930\t100000.00",
    '#VER\t""\t"1"\t20250116\t"Kundbetalning"\t20260508',
    "{",
    "#TRANS\t1930\t{}\t12500.00",
    "#TRANS\t1510\t{}\t-12500.00",
    "}",
  )
  YEAR_2026 = sie(
    *HEADER,
    "#FORMAT\tPC8",
    "#RAR 0 20260101 20261231",
    '#KONTO\t1510\t"Kundfordringar"',
    '#KTYP\t1510\t"T"',
    '#KONTO\t1930\t"Företagskonto"',
    '#KTYP\t1930\t"T"',
    "#IB\t0\t1510\t75000.00",
    "#IB\t0\t1930\t125000.00",
    "#UB\t0\t1510\t75000.00",
    "#UB\t0\t1930\t125000.00",
  )

  def test_reads_a_year_with_vouchers(self) -> None:
    parsed = parse_sie_file(self.YEAR_2025)
    assert amounts(parsed["openingBalances"]) == [("1510", 50000), ("1930", 100000)]
    assert [(a["number"], a["name"]) for a in parsed["accounts"]] == [("1510", "Kundfordringar"), ("1930", "Företagskonto"), ("3001", "Försäljning")]
    assert [amounts(read["lines"]) for read in parsed["vouchers"]] == [[("1930", 12500), ("1510", -12500)]]
    assert (parsed["stats"]["fiscalYearStart"], parsed["stats"]["fiscalYearEnd"]) == ("2025-01-01", "2025-12-31")
    assert parsed["header"]["kontoPlanType"] == "EUBAS97"

  def test_the_account_type_is_the_letter_quoted_or_not(self) -> None:
    assert [parse_sie_file(year)["accounts"][0]["accountType"] for year in (self.YEAR_2025, self.YEAR_2026)] == ["T", "T"]

  def test_reads_a_year_of_balances_only(self) -> None:
    parsed = parse_sie_file(self.YEAR_2026)
    assert (len(parsed["openingBalances"]), len(parsed["closingBalances"]), parsed["vouchers"]) == (2, 2, [])
    assert parsed["stats"]["fiscalYearStart"] == "2026-01-01"

  def test_keeps_a_tab_inside_a_quoted_text(self) -> None:
    assert parse_sie_file('#FLAGGA\t0\n#FNAMN\t"Has\ttab inside"')["header"]["companyName"] == "Has\ttab inside"

  def test_a_run_of_blanks_and_tabs_is_one_separator(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, '#KONTO\t \t1510\t"Kund"', "#IB \t 0\t \t1510 \t50000.00"))
    assert (numbers(parsed), amounts(parsed["openingBalances"])) == (["1510"], [("1510", 50000)])


class TestNothingRead:
  """Records are there and none was read: the parser says so rather than import an empty file."""

  @staticmethod
  def diagnosis(parsed: dict[str, Any], tag: str) -> list[str]:
    return [message for message in said(parsed, "warning", tag) if f"#{tag}-rader hittades" in message]

  def test_ib_records_none_of_which_could_be_read(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, "#IB", "#IB"))
    assert parsed["openingBalances"] == []
    [warning] = self.diagnosis(parsed, "IB")
    assert "2 #IB-rader" in warning
    assert "fältavskiljare och teckenkodning" in warning

  def test_vouchers_without_a_block(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, '#VER A 1 20240115 "Test1"', '#VER A 2 20240116 "Test2"'))
    assert (parsed["vouchers"], said(parsed, "error", "VER")) == ([], [])
    [warning] = self.diagnosis(parsed, "VER")
    assert "2 #VER-rader" in warning

  def test_is_not_said_when_the_records_own_error_says_why(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, "#VER", "#VER"))
    assert parsed["vouchers"] == []
    assert said(parsed, "error", "VER") != []
    assert self.diagnosis(parsed, "VER") == []

  def test_a_year_just_opened_has_nothing_to_warn_of(self) -> None:
    parsed = parse_sie_file(sie(*HEAD, '#KONTO 1930 "Bank"'))
    assert (said(parsed, "warning", "IB"), said(parsed, "warning", "VER")) == ([], [])


class TestFiscalYears:
  """Every #RAR is checked. A year longer than BFL 3 kap. allows is kept: the import refuses it with the real dates."""

  @staticmethod
  def read(*years: str) -> tuple[list[tuple[int, str, str]], list[str]]:
    parsed = parse_sie_file(sie(*SIE4, *years))
    return [(year["yearIndex"], year["start"], year["end"]) for year in parsed["header"]["fiscalYears"]], said(parsed)

  def test_several_years(self) -> None:
    years, messages = self.read("#RAR 0 20240101 20241231", "#RAR -1 20230101 20231231", "#RAR -2 20220101 20221231")
    assert years == [(0, "2024-01-01", "2024-12-31"), (-1, "2023-01-01", "2023-12-31"), (-2, "2022-01-01", "2022-12-31")]
    assert messages == []

  def test_eighteen_months_are_allowed(self) -> None:
    assert self.read("#RAR 0 20230701 20241231") == ([(0, "2023-07-01", "2024-12-31")], [])

  @pytest.mark.parametrize(
    ("record", "message"),
    [
      ("#RAR abc 20230101 20231231", "Ogiltigt årsindex"),
      ("#RAR -1 20230101 20230230", "Invalid fiscal year dates"),
      ("#RAR -1 20231231 20230101", "ligger före startdatumet"),
    ],
  )
  def test_a_damaged_record_is_skipped(self, record: str, message: str) -> None:
    years, messages = self.read("#RAR 0 20240101 20241231", record)
    assert [year[0] for year in years] == [0]
    assert any(message in said for said in messages)

  def test_the_current_year_with_an_impossible_date_is_skipped_too(self) -> None:
    years, messages = self.read("#RAR 0 20240101 20240230")
    assert years == []
    assert any("Invalid fiscal year dates" in message for message in messages)

  def test_a_year_too_long_is_kept_with_a_warning(self) -> None:
    years, messages = self.read("#RAR 0 20240101 20241231", "#RAR -1 20220101 20231231")
    assert len(years) == 2
    assert any("24 månader" in message and "BFL 3 kap." in message for message in messages)
    years, messages = self.read("#RAR 0 20230101 20241231")
    assert years == [(0, "2023-01-01", "2024-12-31")]
    assert any("högst 18 månader" in message for message in messages)
