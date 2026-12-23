"""Which Enable Banking connections an Open Payments connection takes over once its accounts are chosen (port of
src/lib/bank-feed/handover.ts; supersede_enable_banking_connection then hands the old row's transactions and cash-account
claims over and revokes it).

The switch used to know only the row its door named. Every door that does not name it (Koppla bank, a resumed flow started
over, an agent's start, a payments link) left the old row live beside the new one: two connections reading the same account.
So the handover is also read from the accounts themselves: an Enable Banking row whose every account it reads is now read by
the Open Payments row (same IBAN and currency) has nothing left to do. A row that still reads an account the new one does
not, or an account without an IBAN, stays live, so no account loses its feed unless the person chose the switch. The row a
switch names is handed over whatever it reads.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from api.cash_accounts.ledger_slots import physical_account_key
from api.transactions.bank_aggregator import ENABLE_BANKING_AGGREGATOR, aggregator_of


def enable_banking_rows_taken_over(*, reads: Iterable[Mapping[str, Any]], replaced: str | None, live: Iterable[Mapping[str, Any]]) -> list[str]:
  """enableBankingRowsTakenOver: the ids. `reads`: the accounts the Open Payments row reads after the choice; `replaced`: the
  Enable Banking row a switch named, if any; `live`: the company's other live connections (any service), each {id,
  aggregator, accounts_data}."""
  covered = {key for account in reads if (key := physical_account_key(account)) is not None}

  def taken_over(row: Mapping[str, Any]) -> bool:
    if replaced and row["id"] == replaced:
      return True
    stored = row.get("accounts_data")
    enabled = [a for a in (stored if isinstance(stored, list) else []) if isinstance(a, Mapping) and a.get("enabled") is True]
    return bool(enabled) and all(physical_account_key(a) in covered for a in enabled)

  return [row["id"] for row in live if aggregator_of(row) == ENABLE_BANKING_AGGREGATOR and taken_over(row)]
