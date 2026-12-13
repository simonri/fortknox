"""Port of lib/bookkeeping/__tests__/client-account-names.test.ts (1 case)."""

from api.accounts.bas_reference import get_bas_reference
from api.accounts.client_account_names import get_account_name


class TestClientAccountDisplayNames:
  # 6211 was labelled "Mobiltelefon", which is BAS 2026's name for 6212, so a
  # mobile plan booked on the landline account looked right on screen. An
  # account is shown with its BAS name or as the bare number, never with
  # another account's name.
  def test_names_the_telephony_accounts_as_bas_2026_does(self) -> None:
    for account in ["6211", "6212"]:
      reference = get_bas_reference(account)
      assert get_account_name(account) in [account, reference["account_name"] if reference else None], account
    assert get_account_name("6212") == "Mobiltelefon"
