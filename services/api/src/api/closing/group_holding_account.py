"""The account a group link's holding is booked on (src/lib/bokslut/group-holding-account.ts).

BAS: the finansiella anläggningstillgångar in 13xx carry a company's holdings in and long-term claims on group and associated companies
(1310 andelar i koncernföretag, 1320 långfristiga fordringar hos koncernföretag, 1330 andelar i intresseföretag, ...). A group link names
the account its holding is booked on, and only such an account."""

import re

GROUP_HOLDING_ACCOUNT_PATTERN = r"13[0-9]{2}"


def is_group_holding_account(account: str) -> bool:
  return re.fullmatch(GROUP_HOLDING_ACCOUNT_PATTERN, account) is not None
