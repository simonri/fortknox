"""src/lib/bokslut/arsredovisning/__tests__/soliditet.test.ts."""

from decimal import Decimal
from typing import Any

from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.multi_year_overview import calculate_soliditet
from api.annual_report.trial_balance import TrialBalancePair


def _row(account: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "account_name": f"Account {account}", "closing_debit": debit, "closing_credit": credit}


class TestCalculateSoliditet:
  def test_returns_none_when_total_assets_are_non_positive(self) -> None:
    assert calculate_soliditet(map_trial_balances_to_k2(TrialBalancePair([], []), None)) is None

  def test_uses_adjusted_equity_and_the_sign_reclassified_balance_sheet_total(self) -> None:
    full = [
      _row("1630", 0, 22_985),
      _row("1930", 17_428.36, 0),
      _row("1940", 749_306.35, 0),
      _row("2081", 0, 25_000),
      _row("2099", 0, 469_542.21),
      _row("2125", 0, 197_574),
      _row("2512", 0, 123_180),
      _row("2518", 101_970, 0),
      _row("2641", 1_387.5, 0),
      _row("2891", 0, 23_223),
      _row("2893", 0, 8_588),
    ]
    mapping = map_trial_balances_to_k2(TrialBalancePair(full, full), None)

    assert {concept: mapping.br[concept].current for concept in _POSTS} == _POSTS
    assert mapping.totals.tillgangar.current == 768_122
    assert mapping.totals.eget_kapital_skulder.current == 768_122
    assert calculate_soliditet(mapping) == Decimal("84.8")

  def test_counts_the_result_of_a_prior_year_that_was_never_closed_in_the_books(self) -> None:
    # crm#1080: 200 000 kr assets, 50 000 kr aktiekapital, 100 000 kr liabilities and a 50 000 kr result still on the result
    # accounts. Equity is 100 000 kr, not the 50 000 kr that is booked.
    rows = [_row("1930", 200_000, 0), _row("2081", 0, 50_000), _row("2440", 0, 100_000), _row("3010", 0, 50_000)]
    pair = TrialBalancePair(rows, rows)

    assert calculate_soliditet(map_trial_balances_to_k2(pair, None, current_is_prior_year=True)) == 50
    # The current year is never derived: its closing has to be booked.
    assert calculate_soliditet(map_trial_balances_to_k2(pair, None)) == 25


_POSTS = {
  "OvrigaFordringarKortfristiga": 1_387,
  "KassaBankExklRedovisningsmedel": 766_735,
  "Skatteskulder": 44_195,
  "OvrigaKortfristigaSkulder": 31_811,
  "Periodiseringsfonder": 197_574,
}
