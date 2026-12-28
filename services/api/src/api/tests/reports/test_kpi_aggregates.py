"""Port of src/lib/reports/__tests__/kpi-aggregates.test.ts. The aggregates are read off real verifikat, where the TS planted the
RPC's answer."""

from decimal import Decimal
from typing import Any

import pytest
from api.common.db_error import DatabaseError
from api.reports import kpi_aggregates
from api.reports.kpi_aggregates import KpiAggregates, build_opening_balances, build_trial_balance_rows, fetch_kpi_aggregates
from api.reports.trial_balance import fetch_trial_balance_chart, generate_trial_balance
from api.tests.reports.conftest import Books, rebuild_summaries
from sqlalchemy import text

ACCOUNTS = {"1930": {"name": "Företagskonto", "class": 1}, "3001": {"name": "Försäljning 25%", "class": 3}}


def sums(account: str, debit: Any, credit: Any) -> dict[str, Any]:
  return {"account_number": account, "debit": Decimal(str(debit)), "credit": Decimal(str(credit))}


def opening_of(*rows: dict[str, Any]) -> KpiAggregates:
  return {"tb": [], "tb_ex_year_end": [], "ob": list(rows), "monthly": []}  # type: ignore[typeddict-item]


@pytest.mark.asyncio
class TestFetch:
  @pytest.mark.parametrize("summaries", [False, True], ids=["from the lines", "from the day summaries"])
  async def test_reads_the_four_sections(self, books: Books, summaries: bool) -> None:
    opening = await books.verifikat("2026-01-01", ("1930", 500, 0), ("2081", 0, 500), source_type="opening_balance")
    await books.verifikat("2026-02-03", ("1930", "125.5", 0), ("3001", 0, "125.5"))
    await books.verifikat("2026-12-31", ("3001", "125.5", 0), ("2099", 0, "125.5"), source_type="year_end")
    if summaries:
      await rebuild_summaries(books)
    aggregates = await fetch_kpi_aggregates(books.session, books.company_id, books.period_id, opening)
    before_closing = [sums("1930", "125.5", 0), sums("3001", 0, "125.5")]
    assert aggregates == {
      "tb": [sums("1930", "125.5", 0), sums("2099", 0, "125.5"), sums("3001", "125.5", "125.5")],
      "tb_ex_year_end": before_closing,
      "ob": [sums("1930", 500, 0), sums("2081", 0, 500)],
      "monthly": [{"year": 2026, "month": 2, "income": Decimal("125.5"), "expenses": 0}],
    }

  async def test_every_section_of_an_empty_period_is_empty(self, books: Books) -> None:
    assert await fetch_kpi_aggregates(books.session, books.company_id, books.period_id, None) == opening_of()

  async def test_a_failed_read_raises_and_names_the_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kpi_aggregates, "_READY", text("SELECT no_such_column FROM companies WHERE id = :company_id"))
    with pytest.raises(DatabaseError, match="get_kpi_report_aggregates failed: .*no_such_column"):
      await fetch_kpi_aggregates(books.session, books.company_id, books.period_id, None)


class TestOpeningBalances:
  def test_the_opening_entrys_sums_add_up_per_account(self) -> None:
    balances = build_opening_balances(opening_of(sums("1930", 5_000, 0), sums("1930", "250.5", 0), sums("2010", 0, "5250.5")), None)
    assert balances == {"1930": {"debit": Decimal("5250.5"), "credit": 0}, "2010": {"debit": 0, "credit": Decimal("5250.5")}}

  def test_the_prior_rows_win_over_the_opening_entry(self) -> None:
    prior = [{"account_number": "1930", "debit": "1500.25", "credit": "0"}, {"account_number": "2440", "debit": None, "credit": 300}]
    balances = build_opening_balances(opening_of(sums("9999", 1, 1)), prior)
    assert balances == {"1930": {"debit": Decimal("1500.25"), "credit": 0}, "2440": {"debit": 0, "credit": 300}}

  def test_nothing_makes_nothing(self) -> None:
    assert build_opening_balances(opening_of(), None) == {}
    assert build_opening_balances(opening_of(sums("9999", 1, 1)), []) == {}


class TestTrialBalanceRows:
  def test_merges_the_opening_and_the_period_accounts(self) -> None:
    opening = {"1930": {"debit": Decimal(5_000), "credit": Decimal(0)}, "2081": {"debit": Decimal(0), "credit": Decimal(25_000)}}
    cash, equity, sales = build_trial_balance_rows(opening, [sums("1930", 12_500, 3_000), sums("3001", 0, 10_000)], ACCOUNTS)
    assert cash == {
      "account_number": "1930",
      "account_name": "Företagskonto",
      "account_class": 1,
      "opening_debit": 5_000,
      "opening_credit": 0,
      "period_debit": 12_500,
      "period_credit": 3_000,
      "closing_debit": 17_500,
      "closing_credit": 3_000,
    }
    assert (equity["account_number"], equity["opening_credit"], equity["period_debit"], equity["period_credit"], equity["closing_credit"]) == (
      "2081",
      25_000,
      0,
      0,
      25_000,
    )
    assert (sales["account_name"], sales["account_class"], sales["opening_debit"], sales["period_credit"], sales["closing_credit"]) == (
      "Försäljning 25%",
      3,
      0,
      10_000,
      10_000,
    )

  def test_an_account_missing_from_the_chart_is_named_by_its_number(self) -> None:
    rows = build_trial_balance_rows({}, [sums("2611", 0, 2_500), sums("X99", 1, 0)], ACCOUNTS)
    assert [(r["account_name"], r["account_class"]) for r in rows] == [("Konto 2611", 2), ("Konto X99", 0)]

  def test_rounds_all_six_amounts_to_ore(self) -> None:
    [row] = build_trial_balance_rows({"1930": {"debit": Decimal("0.1"), "credit": Decimal(0)}}, [sums("1930", "0.2", "0.005")], ACCOUNTS)
    amounts = [value for key, value in row.items() if key.endswith(("_debit", "_credit"))]
    assert amounts == [Decimal(a) for a in ("0.1", "0", "0.2", "0.01", "0.3", "0.01")]

  def test_sorts_by_account_number(self) -> None:
    rows = build_trial_balance_rows({}, [sums(account, 1, 0) for account in ("8999", "1510", "2440")], ACCOUNTS)
    assert [r["account_number"] for r in rows] == ["1510", "2440", "8999"]

  def test_nothing_makes_no_rows(self) -> None:
    assert build_trial_balance_rows({}, [], ACCOUNTS) == []

  @pytest.mark.asyncio
  async def test_the_rows_are_the_trial_balances_own(self, books: Books) -> None:
    """Repeated accounts, accounts missing from the chart, IB-only and period-only ones: the KPI page and Saldobalans agree."""
    await books.accounts(k1930="Företagskonto", k3001="Försäljning")
    opening = await books.verifikat("2026-01-01", ("1930", "0.1", 0), ("1930", "0.2", 0), ("2440", 0, "1234.56"), ("2091", "1234.26", 0))
    await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": books.period_id})
    await books.verifikat("2026-02-01", ("1930", "1000.1", 0), ("1930", 0, "0.7"), ("3001", 0, "800.05"), ("6071", "199.99", 0), ("2650", 0, "399.34"))
    await books.verifikat("2026-03-01", ("1930", "0.2", 0), ("3740", 0, "0.2"))
    aggregates = await fetch_kpi_aggregates(books.session, books.company_id, books.period_id, opening)
    chart = await fetch_trial_balance_chart(books.session, books.company_id)
    names = {a["account_number"]: {"name": a["account_name"], "class": a["account_class"]} for a in chart}
    rows = build_trial_balance_rows(build_opening_balances(aggregates, None), aggregates["tb"], names)
    balance = await generate_trial_balance(books.session, books.company_id, books.period_id, closing_entry="include")
    assert rows == balance["rows"]
    assert (rows[0]["opening_debit"], rows[0]["closing_debit"], rows[0]["closing_credit"]) == (Decimal("0.3"), Decimal("1000.6"), Decimal("0.7"))
    assert [r["account_number"] for r in rows] == ["1930", "2091", "2440", "2650", "3001", "3740", "6071"]
