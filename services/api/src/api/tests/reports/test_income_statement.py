"""Ports of src/lib/reports/__tests__/income-statement.test.ts and income-statement-bokio-integration.test.ts. The sections and sums
are read off trial balance rows, as there; which entries and which window reach them, off real verifikat."""

from decimal import Decimal
from typing import Any

import pytest
from api.accounts.bas_reference import BAS_REFERENCE
from api.reports.income_statement import build_income_statement_from_rows, generate_income_statement
from api.reports.trial_balance import TrialBalanceRow
from api.tests.reports.closed_year import tb_row
from api.tests.reports.conftest import Books


def tb(account: str, balance: Any) -> TrialBalanceRow:
  """A row by its closing balance: debit when positive, credit when negative."""
  amount = Decimal(str(balance))
  row = tb_row(account, f"Konto {account}", 0)
  row["closing_debit"], row["closing_credit"] = max(amount, Decimal(0)), max(-amount, Decimal(0))
  return row


def statement(**balances: Any) -> dict[str, Any]:
  """Of k3001=-100 rows: credit when negative."""
  return build_income_statement_from_rows([tb(key.removeprefix("k"), balance) for key, balance in balances.items()])


def outline(sections: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  return {s["title"]: {r["account_number"]: r["amount"] for r in s["rows"]} for s in sections}


class TestSections:
  def test_an_empty_report_without_rows(self) -> None:
    report = statement()
    assert [report[f"{kind}_sections"] for kind in ("revenue", "expense", "financial")] == [[], [], []]
    assert report["net_result"] == 0

  def test_revenue_is_credit_normal(self) -> None:
    report = statement(k3001=-10000, k3002=-5000)
    assert outline(report["revenue_sections"]) == {"Huvudintäkter": {"3001": 10000, "3002": 5000}}
    assert report["total_revenue"] == 15000

  def test_expenses_are_debit_normal(self) -> None:
    report = statement(k5010=8000, k6200=2000)
    assert outline(report["expense_sections"]) == {"Lokalkostnader": {"5010": 8000}, "Tele och post": {"6200": 2000}}
    assert report["total_expenses"] == 10000

  def test_financial_items_are_credit_less_debit(self) -> None:
    assert outline(statement(k8310=-500, k8410=300)["financial_sections"]) == {"Ränteintäkter": {"8310": 500}, "Räntekostnader": {"8410": -300}}

  def test_the_net_result_is_revenue_less_expenses_plus_financial(self) -> None:
    report = statement(k3001=-20000, k5010=8000, k8310=-1000)
    assert [report[key] for key in ("total_revenue", "total_expenses", "total_financial", "net_result")] == [20000, 8000, 1000, 13000]

  def test_leaves_out_rows_that_round_to_nothing(self) -> None:
    assert outline(statement(k3001=-10000, k3002="-0.004")["revenue_sections"]) == {"Huvudintäkter": {"3001": 10000}}

  def test_leaves_out_sections_that_hold_nothing(self) -> None:
    assert list(outline(statement(k3001=-5000, k3601="-0.001")["revenue_sections"])) == ["Huvudintäkter"]

  def test_half_an_ore_rounds_up_to_a_row_of_its_own(self) -> None:
    [section] = statement(k3001=-10000, k3002="-0.004", k3003="-0.005")["revenue_sections"]
    assert [r["account_number"] for r in section["rows"]] == ["3001", "3003"]

  def test_the_subtotal_is_over_the_hidden_rows_too(self) -> None:
    [section] = statement(k3001=-10000, k3002="-0.004")["revenue_sections"]
    assert (len(section["rows"]), section["subtotal"]) == (1, 10000)

  @pytest.mark.parametrize("account", ["k8999", "k8990"])
  def test_arets_resultat_is_no_financial_item(self, account: str) -> None:
    """8990-8999: an import's closing voucher (Bokio's "Yearly result", D 8999 / K 2099) would cancel the computed result."""
    report = statement(k3001=-370000, k5010=149000, **{account: 221000})
    assert report["financial_sections"] == []
    assert [report[key] for key in ("total_revenue", "total_expenses", "total_financial", "net_result")] == [370000, 149000, 0, 221000]

  def test_other_class_8_accounts_stay(self) -> None:
    report = statement(k3001=-100000, k8310=-500, k8410=200, k8999=100300)
    assert list(outline(report["financial_sections"])) == ["Ränteintäkter", "Räntekostnader"]
    assert (report["total_financial"], report["net_result"]) == (300, 100300)

  def test_the_balance_sheet_accounts_stay_out(self) -> None:
    report = statement(k1930=50000, k2440=-10000, k3001=-40000)
    assert (len(report["revenue_sections"]), report["expense_sections"], report["financial_sections"]) == (1, [], [])
    assert report["total_revenue"] == 40000

  def test_energikostnader_count(self) -> None:
    """Group 53 was missing from the labels, and 53xx from the totals."""
    report = statement(k3001=-100000, k5310=18000)
    assert (report["total_expenses"], report["net_result"]) == (18000, 82000)
    assert outline(report["expense_sections"]) == {"Energikostnader": {"5310": 18000}}

  def test_group_54_is_named_as_the_bas_group(self) -> None:
    name = next(a["account_name"] for a in BAS_REFERENCE if a["account_number"] == "5400").replace(" (gruppkonto)", "")
    [section] = statement(k5410=4000, k5420=6000)["expense_sections"]
    assert section["title"] == name == "Förbrukningsinventarier och förbrukningsmaterial"
    assert ([r["account_number"] for r in section["rows"]], section["subtotal"]) == (["5410", "5420"], 10000)

  def test_an_account_of_no_known_group_is_never_dropped(self) -> None:
    # 71 has no label of its own.
    report = statement(k3001=-100000, k4810=1000, k5310=2000, k6710=3000, k7110=4000)
    assert (report["total_expenses"], report["net_result"]) == (10000, 90000)
    assert {account for rows in outline(report["expense_sections"]).values() for account in rows} == {"4810", "5310", "6710", "7110"}
    assert report["expense_sections"][-1]["title"] == "Övriga kostnader"

  def test_the_total_is_the_sum_of_every_class_4_to_7_row(self) -> None:
    report = statement(k5010=8000, k5310=2500, k4810=1500, k6710=500, k7010=40000)
    assert report["total_expenses"] == sum(section["subtotal"] for section in report["expense_sections"]) == 52500


class TestStatutoryLines:
  def test_splits_class_3_into_its_three_lines(self) -> None:
    report = statement(
      k3001=-100000, k3401=-2500, k3740="0.4", k3840=-8000, k3973="-1200.55", k4010=30000, k5010=12000, k7010=25000, k7832=4000, k8410=700, k8910=8000
    )
    lines = [report[key] for key in ("nettoomsattning", "aktiverat_arbete", "ovriga_rorelseintakter")]
    assert lines == [Decimal("102499.6"), 8000, Decimal("1200.55")]
    assert report["total_revenue"] == sum(lines) == Decimal("111700.15")
    assert [report[key] for key in ("total_expenses", "rorelseresultat", "net_result")] == [71000, Decimal("40700.15"), Decimal("32000.15")]
    assert (report["definitions"]["nettoomsattning"]["accounts"], report["definitions"]["total_revenue"]["accounts"]) == ("3000-3799", "3000-3999")

  @pytest.mark.asyncio
  async def test_reads_the_books_before_every_bokslut_entry(self, books: Books) -> None:
    """What definitions.basis promises: rewrite the basis with it if this moves (#1051 stage 2)."""
    await books.verifikat("2026-06-01", ("1930", 9000, 0), ("3001", 0, 9000))
    await books.verifikat("2026-12-31", ("8910", 1000, 0), ("2512", 0, 1000), source_type="year_end")
    await books.verifikat("2026-12-31", ("7832", 500, 0), ("1229", 0, 500), source_type="year_end")
    report = await generate_income_statement(books.session, books.company_id, books.period_id)
    assert (report["net_result"], report["expense_sections"], report["financial_sections"]) == (9000, [], [])


@pytest.mark.asyncio
class TestWindow:
  """10 000 kr of January revenue and 5 000 kr of July's: July alone is 5 000."""

  @staticmethod
  async def report(books: Books, **window: str) -> dict[str, Any]:
    await books.verifikat("2026-01-15", ("1930", 4000, 0), ("5010", 6000, 0), ("3001", 0, 10000))
    await books.verifikat("2026-07-15", ("1930", 4050, 0), ("5010", 1000, 0), ("3001", 0, 5000), ("3990", 0, 50))
    await books.verifikat("2026-08-15", ("1930", 99, 0), ("3001", 0, 99))
    return await generate_income_statement(books.session, books.company_id, books.period_id, **window)

  async def test_sums_the_windows_movements_from_a_from_date(self, books: Books) -> None:
    report = await self.report(books, from_date="2026-07-01", to_date="2026-07-31")
    assert [report[key] for key in ("total_revenue", "total_expenses", "net_result")] == [5050, 1000, 4050]
    assert [report[key] for key in ("nettoomsattning", "ovriga_rorelseintakter", "rorelseresultat")] == [5000, 50, 4050]

  async def test_is_the_year_to_date_without_one(self, books: Books) -> None:
    report = await self.report(books, to_date="2026-07-31")
    assert [report[key] for key in ("total_revenue", "total_expenses", "net_result")] == [15050, 7000, 8050]


class TestBokioYears:
  """The customer's SIE files Accounted reads here are in no repository (its own suite skips them there): the same totals as rows."""

  def test_a_year_with_its_closing_voucher_keeps_its_computed_result(self) -> None:
    # V194 "Yearly result": D 8999 / K 2099 of 221 316,27, 410 kr of öresutjämning in it.
    report = statement(k1930="220906.27", k2099="-221316.27", k3001="-370314.68", k5010="149408.41", k8999="221316.27")
    assert [report[key] for key in ("total_revenue", "total_expenses", "net_result")] == [Decimal("370314.68"), Decimal("149408.41"), Decimal("220906.27")]
    assert "8999" not in {account for rows in outline(report["financial_sections"]).values() for account in rows}

  def test_a_year_without_one_is_the_sum_of_its_result_accounts(self) -> None:
    assert statement(k1930="540702.71", k3001="-690111.12", k5010="149408.41")["net_result"] == Decimal("540702.71")
