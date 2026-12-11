"""split_csv_records (lib/csv-records.ts) and the Swedish month names (lib/dates/swedish-months.ts). Neither TS file has a
test of its own (their callers' tests cover them upstream); these pin the behaviour the docstrings promise."""

from api.common.csv_records import split_csv_records
from api.common.swedish_months import SWEDISH_MONTH_NAMES, swedish_month_name


class TestSplitCsvRecords:
  def test_honours_a_quoted_delimiter_a_doubled_quote_and_a_quoted_line_break(self) -> None:
    out = split_csv_records('1930;"Bank; konto";"Säger ""hej"""\r\n2440;"Rad1\r\nRad2";x', ";")
    assert out.records == [["1930", "Bank; konto", 'Säger "hej"'], ["2440", "Rad1\r\nRad2", "x"]]
    assert out.unterminated is False

  def test_cr_lf_and_crlf_all_end_a_record_and_blank_lines_make_none(self) -> None:
    out = split_csv_records("a,b\rc,d\n\n  ,\t\ne,f\r\n", ",")
    assert out.records == [["a", "b"], ["c", "d"], ["e", "f"]]

  def test_reports_a_file_that_stops_mid_field(self) -> None:
    out = split_csv_records('a;b\nc;"cut', ";")
    assert out.records == [["a", "b"], ["c", "cut"]]
    assert out.unterminated is True

  def test_a_record_of_js_whitespace_only_is_blank_but_a_unit_separator_is_content(self) -> None:
    # String.prototype.trim strips U+FEFF and keeps U+001F; Python's str.strip() does the opposite.
    assert split_csv_records("﻿; \n", ";").records == []
    assert split_csv_records("\u001f\n", ";").records == [["\u001f"]]


class TestSwedishMonths:
  def test_names_months_one_to_twelve_lowercase(self) -> None:
    assert len(SWEDISH_MONTH_NAMES) == 12
    assert swedish_month_name(1) == "januari"
    assert swedish_month_name(6) == "juni"
    assert swedish_month_name(12) == "december"

  def test_a_month_outside_one_to_twelve_has_no_name(self) -> None:
    assert swedish_month_name(0) is None
    assert swedish_month_name(13) is None
