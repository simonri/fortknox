"""The accounts a group link's holding can be booked on (src/lib/bokslut/group-holding-account.ts)."""

import pytest
from api.closing.group_holding_account import is_group_holding_account


@pytest.mark.parametrize("account", ["1300", "1310", "1330", "1399"])
def test_a_13xx_account_carries_a_holding(account: str) -> None:
  assert is_group_holding_account(account)


# JavaScript's $ and [0-9]: no line break at the end, ASCII digits only.
@pytest.mark.parametrize("account", ["", "131", "1290", "1410", "13100", " 1310", "1310\n", "131a", "13١٠"])
def test_no_other_account_does(account: str) -> None:
  assert not is_group_holding_account(account)
