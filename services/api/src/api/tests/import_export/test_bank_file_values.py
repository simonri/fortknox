"""The dates and currency totals of bank files (port of src/lib/import/bank-file/__tests__/date-utils.test.ts and
currency-summary.test.ts)."""

from decimal import Decimal

import pytest
from api.sie.bank_file.currency_summary import summarize_by_currency
from api.sie.bank_file.date_utils import normalize_date
from api.sie.bank_file.types import ParsedBankTransaction


class TestNormalizeDate:
  @pytest.mark.parametrize(
    ("raw", "hint", "day"),
    [
      ("2024-01-15", None, "2024-01-15"),
      ("2026-12-31", None, "2026-12-31"),
      ("15.01.2024", None, "2024-01-15"),
      ("31.12.2026", None, "2026-12-31"),
      ("5.1.2024", None, "2024-01-05"),
      ("9.3.2025", None, "2025-03-09"),
      ("15/01/2024", None, "2024-01-15"),
      ("31/12/2026", None, "2026-12-31"),
      ("5/1/2024", None, "2024-01-05"),
      ("01/15/2024", "MM/DD/YYYY", "2024-01-15"),
      ("12/31/2026", "MM/DD/YYYY", "2026-12-31"),
      ("20240115", None, "2024-01-15"),
      ("20261231", None, "2026-12-31"),
      ("2024/01/15", None, "2024-01-15"),
      ("2026/12/31", None, "2026-12-31"),
      (" 2024-01-15 ", None, "2024-01-15"),
      ("  15.01.2024  ", None, "2024-01-15"),
      ("2024-02-29", None, "2024-02-29"),
    ],
  )
  def test_reads_every_layout_a_bank_writes(self, raw: str, hint: str | None, day: str) -> None:
    assert normalize_date(raw, hint) == day

  @pytest.mark.parametrize("raw", ["", None, "   "])
  def test_is_none_for_an_empty_cell(self, raw: str | None) -> None:
    assert normalize_date(raw) is None

  @pytest.mark.parametrize("raw", ["Jan 15, 2024", "15-Jan-2024", "abc", "2024"])
  def test_is_none_for_a_layout_it_does_not_know(self, raw: str) -> None:
    assert normalize_date(raw) is None

  @pytest.mark.parametrize(
    "raw", ["2024-13-01", "2024-00-01", "2024-02-30", "2024-04-31", "2024-01-32", "2024-01-00", "2023-02-29", "1899-01-01", "2101-01-01"]
  )
  def test_is_none_for_a_day_that_does_not_exist_or_a_year_out_of_range(self, raw: str) -> None:
    assert normalize_date(raw) is None


def _tx(amount: str, currency: str) -> ParsedBankTransaction:
  return {"date": "2026-07-01", "description": "Test", "amount": Decimal(amount), "currency": currency}


class TestSummarizeByCurrency:
  def test_groups_income_and_expenses_per_currency_instead_of_mixing_them(self) -> None:
    rows = [_tx("2500", "USD"), _tx("-100.5", "USD"), _tx("1000", "SEK"), _tx("-250", "SEK"), _tx("-30", "EUR")]
    assert summarize_by_currency(rows) == [
      {"currency": "EUR", "total_income": 0, "total_expenses": -30},
      {"currency": "SEK", "total_income": 1000, "total_expenses": -250},
      {"currency": "USD", "total_income": 2500, "total_expenses": Decimal("-100.5")},
    ]

  def test_takes_a_missing_currency_for_sek_and_rounds_the_sum_to_the_ore(self) -> None:
    assert summarize_by_currency([_tx("0.105", "")] * 2) == [{"currency": "SEK", "total_income": Decimal("0.21"), "total_expenses": 0}]

  def test_is_empty_for_no_transactions(self) -> None:
    assert summarize_by_currency([]) == []
