"""Port of src/lib/reports/__tests__/balance-sheet.test.ts."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.reports import balance_sheet
from api.reports.balance_sheet import balance_sheet_from_trial_balance, generate_balance_sheet
from api.reports.trial_balance import TrialBalanceRow
from api.tests.reports import closed_year


def tb(account: str, balance: Any, name: str = "Konto", account_class: Any = "of the number") -> TrialBalanceRow:
  """A row by its closing balance: debit when positive, credit when negative."""
  amount = Decimal(str(balance))
  row = closed_year.tb_row(account, name, 0)
  row["closing_debit"], row["closing_credit"] = max(amount, Decimal(0)), max(-amount, Decimal(0))
  if account_class != "of the number":
    row["account_class"] = account_class
  return row


def sheet(*rows: TrialBalanceRow) -> dict[str, Any]:
  return balance_sheet_from_trial_balance(rows)


def outline(sections: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any], Any]]:
  return [(s["title"], {r["account_number"]: r["amount"] for r in s["rows"]}, s["subtotal"]) for s in sections]


class TestBalanceSheet:
  def test_an_empty_report_without_rows(self) -> None:
    report = sheet()
    assert (report["asset_sections"], report["equity_liability_sections"]) == ([], [])
    assert (report["total_assets"], report["total_equity_liabilities"]) == (0, 0)

  def test_assets_are_debit_normal(self) -> None:
    report = sheet(tb("1510", 15000), tb("1930", 50000))
    assert outline(report["asset_sections"]) == [("Kundfordringar", {"1510": 15000}, 15000), ("Kassa och bank", {"1930": 50000}, 50000)]
    assert report["total_assets"] == 65000

  def test_equity_and_liabilities_are_credit_normal(self) -> None:
    report = sheet(tb("2010", -30000), tb("2440", -10000))
    assert outline(report["equity_liability_sections"]) == [("Eget kapital", {"2010": 30000}, 30000), ("Kortfristiga skulder", {"2440": 10000}, 10000)]
    assert report["total_equity_liabilities"] == 40000

  def test_leaves_out_rows_below_half_an_ore(self) -> None:
    [bank] = sheet(tb("1930", 50000), tb("1940", "0.003"))["asset_sections"]
    assert [r["account_number"] for r in bank["rows"]] == ["1930"]

  def test_leaves_out_sections_that_hold_nothing(self) -> None:
    assert [s["title"] for s in sheet(tb("1930", 50000), tb("1010", "0.001"))["asset_sections"]] == ["Kassa och bank"]

  def test_groups_by_two_digit_prefix(self) -> None:
    assert outline(sheet(tb("1510", 10000), tb("1520", 2000))["asset_sections"]) == [("Kundfordringar", {"1510": 10000, "1520": 2000}, 12000)]

  def test_the_result_accounts_show_only_as_the_computed_result(self) -> None:
    """Eget kapital opens for it even without a 20xx account."""
    report = sheet(tb("1930", 50000), tb("3001", -40000), tb("5010", 8000), tb("8310", -500))
    assert len(report["asset_sections"]) == 1
    [equity] = report["equity_liability_sections"]
    assert (equity["title"], equity["subtotal"]) == ("Eget kapital", 32500)
    assert equity["rows"] == [{"account_number": "", "account_name": "Beräknat resultat", "amount": 32500}]
    assert (report["total_assets"], report["total_equity_liabilities"]) == (50000, 32500)

  def test_a_result_without_equity_accounts_still_comes_before_the_liabilities(self) -> None:
    report = sheet(tb("1930", 15000), tb("2440", -10000), tb("3001", -5000))
    assert [s["title"] for s in report["equity_liability_sections"]] == ["Eget kapital", "Kortfristiga skulder"]

  def test_a_loss_is_inside_eget_kapital_before_the_liabilities(self) -> None:
    report = sheet(tb("1930", 35000), tb("2081", -50000), tb("2440", -15000), tb("3001", -10000), tb("5420", 40000))
    assert outline(report["equity_liability_sections"]) == [
      ("Eget kapital", {"2081": 50000, "": -30000}, 20000),
      ("Kortfristiga skulder", {"2440": 15000}, 15000),
    ]
    assert report["total_assets"] == report["total_equity_liabilities"] == 35000
    assert "imbalance_diagnosis" not in report

  def test_a_profit_is_inside_eget_kapital(self) -> None:
    report = sheet(tb("1930", "87500.55"), tb("2081", -25000), tb("2091", -10000), tb("2440", -12500), tb("3001", "-60000.55"), tb("5010", 20000))
    assert [s["title"] for s in report["equity_liability_sections"]] == ["Eget kapital", "Kortfristiga skulder"]
    equity = report["equity_liability_sections"][0]
    assert equity["rows"][-1] == {"account_number": "", "account_name": "Beräknat resultat", "amount": Decimal("40000.55")}
    assert equity["subtotal"] == Decimal("75000.55")
    assert report["total_equity_liabilities"] == report["total_assets"] == Decimal("87500.55")

  @pytest.mark.parametrize(("account", "account_class"), [("9999", 9), ("0999", None)])
  def test_a_resultatavslut_whose_counter_line_is_outside_class_3_to_8_counts_the_result_once(self, account: str, account_class: int | None) -> None:
    """Issue #1333: 2099 already carries the result, and a class 9 or class-less row offsets the class 3-8 net."""
    report = sheet(tb("1930", 105000), tb("2010", -100000), tb("2099", -5000), tb("3001", -5000), tb(account, 5000, account_class=account_class))
    assert outline(report["equity_liability_sections"]) == [("Eget kapital", {"2010": 100000, "2099": 5000}, 105000)]
    assert report["total_assets"] == report["total_equity_liabilities"] == 105000
    assert "imbalance_diagnosis" not in report

  def test_an_asset_with_a_net_credit_is_negative(self) -> None:
    report = sheet(tb("1930", 50000), tb("1510", -5000))
    assert outline(report["asset_sections"])[0] == ("Kundfordringar", {"1510": -5000}, -5000)
    assert report["total_assets"] == 45000

  def test_0004_rounds_away_and_0005_to_an_ore(self) -> None:
    [bank] = sheet(tb("1930", 1000), tb("1940", "0.004"), tb("1950", "0.005"))["asset_sections"]
    assert [r["account_number"] for r in bank["rows"]] == ["1930", "1950"]

  def test_a_report_that_does_not_balance_says_why(self) -> None:
    report = sheet(tb("1930", 1097), tb("2440", -1000))
    assert report["total_assets"] - report["total_equity_liabilities"] == 97
    assert report["imbalance_diagnosis"]["differens"] == 97

  def test_a_balanced_report_carries_no_diagnosis(self) -> None:
    assert "imbalance_diagnosis" not in sheet(tb("1930", 1000), tb("2440", -1000))

  def test_subtotals_to_the_ore(self) -> None:
    report = sheet(tb("1930", "33.33"), tb("1940", "33.33"), tb("1950", "33.34"))
    assert (report["asset_sections"][0]["subtotal"], report["total_assets"]) == (100, 100)

  def test_a_closed_year_shows_the_same_equity_as_before_its_resultatavslut(self) -> None:
    """The shared closed-year fixture: 2099 carries what the result accounts did."""
    views: Mapping[str, dict[str, Any]] = {mode: sheet(*closed_year.rows_for_mode(mode)) for mode in ("exclude-final", "include")}
    for report in views.values():
      assert report["equity_liability_sections"][0]["subtotal"] == 25_000 + closed_year.NET_RESULT
      assert report["total_assets"] == report["total_equity_liabilities"]
    for mode in ("exclude-final", "exclude-all-year-end", "include"):
      assert closed_year.balances_to_zero(closed_year.rows_for_mode(mode)) == 0

  @pytest.mark.asyncio
  async def test_reads_the_trial_balance_with_the_resultatavslut_in_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
    read = AsyncMock(return_value={"rows": [tb("1930", 5)]})
    monkeypatch.setattr(balance_sheet, "generate_trial_balance", read)
    session, company, period = AsyncMock(), uuid4(), uuid4()
    assert (await generate_balance_sheet(session, company, period, from_date="2026-02-01", to_date="2026-03-31"))["total_assets"] == 5
    read.assert_awaited_once_with(session, company, period, closing_entry="include", from_date="2026-02-01", to_date="2026-03-31")
