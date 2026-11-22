"""Port of src/lib/salary/payment/__tests__/effective-net.test.ts (4 cases): effectiveNetPayout, the payout a manual
tax override shifts by the difference to the calculated tax."""

from decimal import Decimal

from api.salary.payment.effective_net import effective_net_payout_double


class TestEffectiveNetPayout:
  def test_returns_net_salary_when_there_is_no_tax_override(self) -> None:
    assert effective_net_payout_double({"net_salary": 24000, "tax_withheld": 8000, "tax_withheld_override": None}) == 24000

  def test_is_zero_for_a_nollkorning(self) -> None:
    assert effective_net_payout_double({"net_salary": 0, "tax_withheld": 0, "tax_withheld_override": None}) == 0

  def test_raises_the_payout_when_tax_is_overridden_lower_than_computed(self) -> None:
    # Computed tax 8000 -> overridden to 5000 means 3000 more reaches the employee.
    assert effective_net_payout_double({"net_salary": 24000, "tax_withheld": 8000, "tax_withheld_override": 5000}) == 27000

  def test_lowers_the_payout_when_tax_is_overridden_higher_than_computed(self) -> None:
    assert effective_net_payout_double({"net_salary": Decimal(24000), "tax_withheld": Decimal(8000), "tax_withheld_override": Decimal(10000)}) == 22000
