"""Port of src/lib/skatteverket/__tests__/format.test.ts."""

import pytest
from api.skatteverket.format import VatPeriodType, format_redovisningsperiod


@pytest.mark.parametrize(
  ("period_type", "year", "period", "fiscal_year_end", "expected"),
  [
    pytest.param("monthly", 2025, 3, None, "202503", id="a monthly filer: the month"),
    pytest.param("monthly", 2025, 12, None, "202512", id="a monthly filer: December"),
    pytest.param("quarterly", 2025, 1, None, "202503", id="a quarterly filer: the quarter's last month"),
    pytest.param("quarterly", 2025, 4, None, "202512", id="a quarterly filer: Q4"),
    pytest.param("yearly", 2025, 1, None, "202512", id="a yearly filer without a fiscal year end: December"),
    # Helårsmoms is reported per räkenskapsår (SFL 26 kap 10-11 §§).
    pytest.param("yearly", 2026, 1, (2026, 6), "202606", id="a broken fiscal year: its own last month"),
    pytest.param("yearly", 2026, 1, (2025, 12), "202512", id="a fiscal year that ended the year before"),
    pytest.param("monthly", 2025, 3, (2026, 6), "202503", id="a month ignores the fiscal year"),
    pytest.param("quarterly", 2025, 2, (2026, 6), "202506", id="a quarter ignores the fiscal year"),
  ],
)
def test_the_redovisningsperiod(period_type: VatPeriodType, year: int, period: int, fiscal_year_end: tuple[int, int] | None, expected: str) -> None:
  assert format_redovisningsperiod(period_type, year, period, fiscal_year_end) == expected
