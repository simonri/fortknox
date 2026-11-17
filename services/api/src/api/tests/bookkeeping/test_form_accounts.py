"""Port of src/lib/bookkeeping/__tests__/form-accounts.test.ts (2 cases; form-accounts.ts was ported early by
bookkeeping.api.03). Both read ledger's BAS reference, so they wait for getBASReference (needs_stub)."""

import pytest
from api.accounts import service as accounts
from api.bookkeeping.form_accounts import FORM_SEEDED_ACCOUNTS, get_form_seeded_account

pytestmark = pytest.mark.needs_stub("api.accounts.service.get_bas_reference")


class TestFormSeededAccounts:
  def test_lists_only_accounts_that_bas_2026_does_not_define(self) -> None:
    for number, account in FORM_SEEDED_ACCOUNTS.items():
      assert accounts.get_bas_reference(number) is None, number
      assert account["account_number"] == number

  def test_keeps_3901_medlemsavgifter_under_bas_group_39_with_the_ink2r_sru_code(self) -> None:
    account = get_form_seeded_account("3901")
    assert account is not None
    group = accounts.get_bas_reference("3900")
    group_sru = group.get("sru_code") if group else None
    expected = {
      "account_name": "Medlemsavgifter",
      "account_class": 3,
      "account_group": "39",
      "account_type": "revenue",
      "normal_balance": "credit",
      "sru_code": group_sru if group_sru is not None else "7413",
    }
    assert {k: account[k] for k in expected} == expected
