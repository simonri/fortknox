"""The dedup scope of a bank account (port of src/lib/bank-feed/account-scope.ts).

It is the middle part of every stored key of the account's rows (`eb_{scope}_...`, api.transactions.external_id): the sync
builds the keys with it and the first import finds the rows an account has stored by it.
"""

from collections.abc import Mapping
from typing import Any

from api.cash_accounts.ledger_slots import normalize_iban


def account_dedup_scope(account: Mapping[str, Any]) -> str:
  """accountDedupScope: the scope the account was first ingested under, else the IBAN, else the provider uid."""
  return account.get("dedup_scope") or normalize_iban(account.get("iban")) or account["uid"]
