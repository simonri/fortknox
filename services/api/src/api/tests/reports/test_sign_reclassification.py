"""Ports of src/lib/reports/__tests__/sign-reclassification.test.ts and sign-reclassification-scope.test.ts."""

from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.reports.balance_sheet import generate_balance_sheet
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES, is_in_ranges, select_reclassified_accounts
from api.tests.reports import closed_year
from api.tests.reports.conftest import Books

RULES = {rule.id: rule for rule in SIGN_RECLASSIFICATION_RULES}
TAX_ACCOUNT = RULES["tax_account_credit_to_liability"]
TAX_LIABILITY = RULES["tax_liability_debit_to_receivable"]
VAT_LIABILITY = RULES["vat_liability_debit_to_receivable"]


def moved(rule: Any, **balances: Any) -> list[str]:
  """Of k1630=-100 balances, debit-positive as the ledger stores them."""
  return sorted(select_reclassified_accounts(rule, {key.removeprefix("k"): Decimal(str(balance)) for key, balance in balances.items()}))


class TestTheRules:
  def test_a_unique_id_each(self) -> None:
    assert len(RULES) == len(SIGN_RECLASSIFICATION_RULES)

  def test_a_swedish_warning_each(self) -> None:
    assert all(rule.warning for rule in SIGN_RECLASSIFICATION_RULES)

  def test_account_numbers_compare_as_strings(self) -> None:
    inside = {account: is_in_ranges(account, [("1630", "1659")]) for account in ("1629", "1630", "1659", "1660")}
    assert inside == {"1629": False, "1630": True, "1659": True, "1660": False}


class TestTheTaxAccount:
  """Each deviating row on its own."""

  def test_moves_a_skattekonto_with_a_credit_balance(self) -> None:
    assert moved(TAX_ACCOUNT, k1630=-22_985) == ["1630"]

  def test_leaves_one_with_a_debit_balance(self) -> None:
    assert moved(TAX_ACCOUNT, k1630=5_000) == []

  def test_does_not_net_a_momsfordran_against_a_skattekontoskuld(self) -> None:
    assert moved(TAX_ACCOUNT, k1630=-20_000, k1650=30_000) == ["1630"]

  def test_ignores_accounts_outside_the_range(self) -> None:
    assert moved(TAX_ACCOUNT, k1510=-50_000) == []


class TestTaxLiabilities:
  """The range as one net."""

  def test_moves_when_paid_f_skatt_exceeds_the_booked_tax(self) -> None:
    assert moved(TAX_LIABILITY, k2512=-60_000, k2518=80_000) == ["2512", "2518"]

  def test_leaves_a_range_that_nets_to_a_liability(self) -> None:
    assert moved(TAX_LIABILITY, k2512=-123_180, k2518=101_970) == []

  def test_moves_every_account_so_the_moved_rows_are_the_deviating_net(self) -> None:
    rows = {"k2512": -10_000, "k2518": 25_000}
    assert sum(rows[f"k{account}"] for account in moved(TAX_LIABILITY, **rows)) == 15_000


class TestVatAccounts:
  def test_moves_a_net_input_vat_receivable(self) -> None:
    assert moved(VAT_LIABILITY, k2641="1387.5") == ["2641"]

  def test_leaves_a_normal_net_vat_liability(self) -> None:
    assert moved(VAT_LIABILITY, k2611=-50_000, k2641=12_000) == []

  def test_nets_output_against_input_vat_first(self) -> None:
    assert moved(VAT_LIABILITY, k2611=-10_000, k2641=12_000) == ["2611", "2641"]


class TestNoise:
  def test_does_not_move_on_drift_below_an_ore(self) -> None:
    assert (moved(TAX_ACCOUNT, k1630="-0.001"), moved(VAT_LIABILITY, k2641="0.001")) == ([], [])

  def test_moves_a_deviation_of_one_ore(self) -> None:
    assert moved(TAX_ACCOUNT, k1630="-0.01") == ["1630"]


class TestStatutorySurfacesReclassifyBySign:
  """A new statutory presentation belongs here: this shipped in the K2 mapper days before INK2R had it. INK2R's own half is
  test_closed_year_statements.TestBalanceSheetPresentation."""

  @staticmethod
  def k2() -> Any:
    return map_trial_balances_to_k2(TrialBalancePair(full=closed_year.CLOSED_ROWS, pre_closing=closed_year.PRE_CLOSING_ROWS), None)

  def test_the_k2_arsredovisning_moves_a_credit_1630_into_skatteskulder(self) -> None:
    br = self.k2().br
    assert br["Skatteskulder"].current == 10_000 + closed_year.TAX_ACCOUNT_CREDIT
    assert br["OvrigaFordringarKortfristiga"].current == closed_year.INPUT_VAT_DEBIT

  def test_and_says_so_in_a_warning(self) -> None:
    warnings = self.k2().warnings
    for accounts in ("1630-1659", "2610-2659"):
      assert any(accounts in warning for warning in warnings)


@pytest.mark.asyncio
class TestAccountOrientedSurfacesDoNot:
  """Balansräkningen is organised by account number: moving 1630 into a liability section would hide the account from whoever
  looks for it by number."""

  @staticmethod
  async def sheet(books: Books) -> dict[str, Any]:
    return await generate_balance_sheet(books.session, books.company_id, await closed_year.book_closed_year(books))

  @staticmethod
  def row(sections: list[dict[str, Any]], account: str) -> tuple[str, Any]:
    [found] = [(s["title"], r["amount"]) for s in sections for r in s["rows"] if r["account_number"] == account]
    return found

  async def test_balansrakningen_keeps_1630_under_its_own_heading_as_a_negative(self, books: Books) -> None:
    report = await self.sheet(books)
    assert self.row(report["asset_sections"], "1630") == ("Övriga kortfristiga fordringar", -closed_year.TAX_ACCOUNT_CREDIT)

  async def test_and_2641_under_moms_och_punktskatter(self, books: Books) -> None:
    report = await self.sheet(books)
    assert self.row(report["equity_liability_sections"], "2641") == ("Moms och punktskatter", -closed_year.INPUT_VAT_DEBIT)

  async def test_and_still_ties_out(self, books: Books) -> None:
    report = await self.sheet(books)
    assert report["total_assets"] == report["total_equity_liabilities"] != 0
