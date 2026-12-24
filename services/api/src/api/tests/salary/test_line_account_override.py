"""Port of the isRunComputedTaxAccount cases of src/lib/salary/__tests__/line-account-override.test.ts (2 of 10). The
other eight cover the forms' account picker, which is web only: apps/web/src/lib/salary/line-account-override.test.ts."""

import pytest
from api.salary.line_account_override import is_run_computed_tax_account


class TestIsRunComputedTaxAccount:
  @pytest.mark.parametrize("account", ["2710", "2719", "2720", "2730", "2731", "2732", "2739"])
  def test_covers_2710_2739_personalskatt_and_the_avgifter_and_sarskild_loneskatt_accounts(self, account: str) -> None:
    assert is_run_computed_tax_account(account)

  @pytest.mark.parametrize("account", ["2709", "2740", "2750", "2790", "2794", "2799", "1613", "7385", "271", "27100", " 2710", ""])
  def test_leaves_the_neighbouring_settlement_accounts_and_anything_not_four_digits_alone(self, account: str) -> None:
    assert not is_run_computed_tax_account(account)
