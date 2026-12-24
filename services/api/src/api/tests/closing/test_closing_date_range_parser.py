"""src/lib/bokslut/accruals/__tests__/date-range-parser.test.ts."""

import pytest
from api.closing.accruals.date_range_parser import ParsedDateRange, parse_invoice_date_range


class TestIsoPatterns:
  @pytest.mark.parametrize(
    ("text", "start", "end"),
    [
      ("period: 2026-01-01 till 2027-12-31", "2026-01-01", "2027-12-31"),
      ("perioden 2026-01-01 - 2026-12-31", "2026-01-01", "2026-12-31"),
      ("2026-01-01-2026-06-30", "2026-01-01", "2026-06-30"),
      ("giltig från 2026-01-01 till 2027-12-31", "2026-01-01", "2027-12-31"),
      ("Faktura 2026-01-01 t.o.m. 2026-12-31", "2026-01-01", "2026-12-31"),
    ],
  )
  def test_parses(self, text: str, start: str, end: str) -> None:
    assert parse_invoice_date_range(text) == ParsedDateRange(start, end)


class TestSwedishLongForm:
  def test_parses_a_day_on_both_sides(self) -> None:
    assert parse_invoice_date_range("period: 1 jan 2026 - 31 dec 2026") == ParsedDateRange("2026-01-01", "2026-12-31")

  def test_parses_the_month_only_form(self) -> None:
    assert parse_invoice_date_range("Premie för perioden jan 2026 till dec 2026") == ParsedDateRange("2026-01-01", "2026-12-31")

  def test_uses_the_last_day_of_a_month_shorter_than_31_days(self) -> None:
    # The same month twice still has a measurable length, so it is a range.
    assert parse_invoice_date_range("feb 2026 till feb 2026") == ParsedDateRange("2026-02-01", "2026-02-28")
    assert parse_invoice_date_range("jan 2026 till feb 2026") == ParsedDateRange("2026-01-01", "2026-02-28")

  def test_handles_a_leap_year(self) -> None:
    assert parse_invoice_date_range("jan 2024 till feb 2024") == ParsedDateRange("2024-01-01", "2024-02-29")

  def test_parses_full_month_names(self) -> None:
    assert parse_invoice_date_range("januari 2026 till december 2026") == ParsedDateRange("2026-01-01", "2026-12-31")


class TestYearMonthForm:
  def test_parses_year_months(self) -> None:
    assert parse_invoice_date_range("Avtal 2026-01 till 2027-12") == ParsedDateRange("2026-01-01", "2027-12-31")

  def test_does_not_misparse_a_full_iso_date_as_a_year_month_prefix(self) -> None:
    assert parse_invoice_date_range("period 2026-01-01 till 2026-12-31") == ParsedDateRange("2026-01-01", "2026-12-31")


class TestRejectedInputs:
  @pytest.mark.parametrize(
    "text",
    [
      pytest.param("Faktura daterad 2026-01-01", id="a single date with no end"),
      pytest.param("Gäller från 2026-01-01", id="a start only"),
      pytest.param("period: 2026-13-01 till 2026-12-31", id="a malformed date"),
      pytest.param("2026-12-31 till 2026-01-01", id="the end before the start"),
      pytest.param("Tack för att du handlar hos oss!", id="irrelevant text"),
      pytest.param("period Q1 2026 till Q2 2026", id="quarters are not in the grammar"),
    ],
  )
  def test_returns_none(self, text: str) -> None:
    assert parse_invoice_date_range(text) is None

  def test_returns_none_for_empty_or_missing_input(self) -> None:
    assert parse_invoice_date_range("") is None
    assert parse_invoice_date_range(None) is None
