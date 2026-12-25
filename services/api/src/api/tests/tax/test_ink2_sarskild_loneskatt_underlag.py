"""Port of src/lib/reports/ink2/__tests__/sarskild-loneskatt-underlag.test.ts (6 cases): INK2 1.4 and 1.5."""

from decimal import Decimal

from api.tax.ink2.sarskild_loneskatt_underlag import SarskildLoneskattUnderlag, compute_sarskild_loneskatt_underlag
from api.tests.tax.ink2_trial_balance import money, trial_balance_row


def compute(**balances: float) -> SarskildLoneskattUnderlag:
  """The underlag from debit-positive account balances, `k7410=...`."""
  return compute_sarskild_loneskatt_underlag([trial_balance_row(account[1:], closing=-money(balance)) for account, balance in balances.items()])


class TestComputeSarskildLoneskattUnderlag:
  def test_files_the_pension_premiums_on_7410_7419_as_the_underlag_ore_dropped(self) -> None:
    # 14 556,15 is 24,26 % of 60 000,60.
    result = compute(k7411=48_000, k7412=12_000.6, k7533=14_556.15)
    assert (result.underlag, result.negativt_underlag, result.warnings) == (60_000, 0, [])

  def test_says_so_when_the_sarskild_loneskatt_is_not_booked(self) -> None:
    result = compute(k7410=100_000)
    assert result.underlag == 100_000
    [warning] = result.warnings
    assert "konto 7533 är 0 kr" in warning
    assert "(100000 kr, punkt 1.4) är 24260 kr" in warning

  def test_says_so_when_the_tax_is_booked_on_a_base_the_declaration_does_not_see(self) -> None:
    assert "konto 7533 är 5000 kr" in compute(k7410=10_000, k7533=5_000).warnings[0]

  def test_points_at_other_pension_cost_accounts_that_may_belong_in_the_underlag(self) -> None:
    result = compute(k7460=30_000)
    assert result.underlag == 0
    [warning] = result.warnings
    assert "Konto 7460" in warning

  def test_files_a_negative_base_on_1_5(self) -> None:
    result = compute(k7410=-4_000.5)
    assert (result.underlag, result.negativt_underlag) == (0, 4_000)

  def test_files_nothing_and_stays_quiet_without_pension_costs(self) -> None:
    assert compute(k7010=300_000) == SarskildLoneskattUnderlag(underlag=0, negativt_underlag=0, booked_slp=Decimal(0), warnings=[])
