"""The service that reaches a connected bank: bank_connections.aggregator (port of src/lib/bank-sync/aggregator.ts,
ported early by banking.delta.07).

bank_connections.provider names the BANK (a slug like 'seb-se'); this names the aggregator between Fortknox and it.
Every row from before Open Payments is 'enable_banking'. A code path that talks to one aggregator filters on its value,
so a connection is never synced, probed, renewed or revoked through the other one: their session ids mean nothing to
each other.
"""

from collections.abc import Mapping
from typing import Any, Literal

type BankAggregator = Literal["enable_banking", "open_payments"]

ENABLE_BANKING_AGGREGATOR: BankAggregator = "enable_banking"
OPEN_PAYMENTS_AGGREGATOR: BankAggregator = "open_payments"

AGGREGATOR_SESSION_NAMESPACE: dict[BankAggregator, str] = {"enable_banking": "enablebanking", "open_payments": "openpayments"}
"""The provider-session namespace of an aggregator (bank_session_revocations.provider)."""

OPEN_PAYMENTS_PROVIDER_SLUG = "open_payments"
"""bank_connections.provider for an Open Payments row: the bank is named by bic and bank_name instead."""

LIVE_CONNECTION_STATUSES = ("active", "pending_selection", "expired", "error")
"""The states in which a row is a connection the company holds: settings lists it, and it keeps the accounts it was
given. A failed sync or a lapsed consent is still that connection; 'pending' is an attempt, 'revoked' is gone."""


def aggregator_of(row: Mapping[str, Any] | None) -> BankAggregator:
  """aggregatorOf: a row's aggregator, Enable Banking when the select did not ask for it."""
  return "open_payments" if row is not None and row.get("aggregator") == "open_payments" else "enable_banking"
