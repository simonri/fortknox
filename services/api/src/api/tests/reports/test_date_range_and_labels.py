"""Ports of src/lib/reports/__tests__/date-range.test.ts and dimension-labels.test.ts."""

import pytest
from api.reports.date_range import DateRange, DateRangeError, parse_report_date_range
from api.reports.dimension_labels import format_line_dimensions, load_dimension_names
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.datastructures import QueryParams

PERIOD = {"period_start": "2026-01-01", "period_end": "2026-12-31"}
NAMES = {"1": "Kostnadsställe", "6": "Projekt"}


class TestParseReportDateRange:
  @pytest.mark.parametrize(
    ("query", "expected"),
    [
      ({}, DateRange()),
      ({"from_date": "2026-03-01", "to_date": "2026-05-31"}, DateRange("2026-03-01", "2026-05-31")),
      ({"from_date": "2026-06-01"}, DateRange("2026-06-01", None)),
    ],
    ids=["no params", "in-period dates", "a single boundary"],
  )
  def test_accepts(self, query: dict[str, str], expected: DateRange) -> None:
    assert parse_report_date_range(QueryParams(query), PERIOD) == expected

  @pytest.mark.parametrize(
    ("query", "message"),
    [
      ({"from_date": "2026/03/01"}, "from_date måste vara på formen YYYY-MM-DD."),
      ({"from_date": "2025-12-31"}, "from_date måste ligga inom räkenskapsåret (2026-01-01: 2026-12-31)."),
      ({"to_date": "2027-01-01"}, "to_date måste ligga inom räkenskapsåret (2026-01-01: 2026-12-31)."),
      ({"from_date": "2026-06-01", "to_date": "2026-05-01"}, "from_date får inte vara efter to_date."),
    ],
    ids=["malformed from_date", "from_date before the period", "to_date after the period", "reversed"],
  )
  def test_refuses(self, query: dict[str, str], message: str) -> None:
    with pytest.raises(DateRangeError) as refused:
      parse_report_date_range(QueryParams(query), PERIOD)
    assert str(refused.value) == message


class TestFormatLineDimensions:
  def test_names_each_tag_after_its_registry_dimension_in_sie_number_order(self) -> None:
    assert format_line_dimensions({"6": "P100", "1": "KS01"}, NAMES) == "Kostnadsställe KS01, Projekt P100"

  def test_keeps_a_tag_whose_number_the_registry_does_not_name(self) -> None:
    assert format_line_dimensions({"20": "X1", "1": "KS01"}, NAMES) == "Kostnadsställe KS01, 20: X1"

  def test_sorts_numerically_not_as_text(self) -> None:
    assert format_line_dimensions({"10": "A", "9": "B"}, {}) == "9: B, 10: A"

  def test_is_empty_for_an_untagged_line_and_skips_blank_codes(self) -> None:
    assert format_line_dimensions(None, NAMES) == format_line_dimensions({}, NAMES) == ""
    assert format_line_dimensions({"1": "  ", "6": "P100"}, NAMES) == "Projekt P100"


@pytest.mark.asyncio
class TestLoadDimensionNames:
  async def test_reads_the_companys_registry_keyed_by_sie_number_as_a_string(self, books: Books) -> None:
    await books.session.execute(text("DELETE FROM dimensions WHERE company_id = :c"), {"c": books.company_id})
    await books.insert("dimensions", sie_dim_no=20, name="Kundsegment")
    await books.insert("dimensions", sie_dim_no=1, name="Kostnadsställe")
    assert list((await load_dimension_names(books.session, books.company_id)).items()) == [("1", "Kostnadsställe"), ("20", "Kundsegment")]

  async def test_raises_when_the_registry_read_fails(self, books: Books) -> None:
    with pytest.raises(DBAPIError):
      await load_dimension_names(books.session, "no-uuid")
