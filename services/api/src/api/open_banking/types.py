"""Enable Banking extension types (port of src/extensions/general/enable-banking/types.ts, banking.api.05).

StoredAccount is one entry of bank_connections.accounts_data. The sync, the account picker and the callback read and
write these entries as plain dicts (JSONB); this TypedDict names the keys and what each means. Keys the TS marked
optional are NotRequired: an absent key is the TS's undefined, which the accounts_data write-back drops.
"""

from typing import NotRequired, TypedDict

# Re-exported from the client for the sync, as types.ts did.
from api.open_banking.api_client import TransactionsFetchStrategy as TransactionsFetchStrategy
from api.open_banking.bank_sync import BankBalanceReference


class StoredAccount(TypedDict):
  uid: str
  iban: NotRequired[str]
  bban: NotRequired[str]
  """Swedish BBAN (clearing number + account number, no separator) when the ASPSP provided one. Display and
  invoice-payee prefill only: dedup keys stay IBAN-then-uid (see dedup_scope)."""
  name: NotRequired[str]
  currency: str
  balance: NotRequired[float]
  available_balance: NotRequired[float]
  """Bank-reported available balance from the same BALANCES response as `balance` (booked). Absent when the ASPSP
  returns no available type."""
  balance_updated_at: NotRequired[str]
  balance_reference: NotRequired[BankBalanceReference | None]
  """The bank's own day and type for `balance`, None when it gave no day. Set only by a balance refresh and sent to
  persist_bank_sync_result, which keeps it on the cash account (stamped with balance_updated_at as fetched_at), never in
  accounts_data."""
  enabled: NotRequired[bool]
  """When False the account is part of the PSD2 consent but not synced. Treated as True if missing (rows that predate
  the per-account toggle)."""
  ledger_account: NotRequired[str]
  """BAS account (e.g. '1930', '1932') the bank-side leg of every transaction from this account posts to."""
  dedup_scope: NotRequired[str]
  """The account scope used when deriving transaction external_ids at first ingest (the normalized IBAN, or the
  provider uid the account had then). Persisted so a re-authorization that mints a new uid keeps producing the same
  external_ids for accounts without an IBAN. The sync falls back to IBAN-then-uid when unset and stamps it."""
  claimed_by_company_id: NotRequired[str]
  claimed_by_company_name: NotRequired[str]
  """Set by the OAuth callback when the account's IBAN is already booked by another of the user's companies: stored
  disabled and never mirrored into this company's cash_accounts."""
  deselected_elsewhere: NotRequired[bool]
  """Set by the OAuth callback when the account arrived deselected because the user chose "Synkas ej" for the same
  IBAN on another connection row; cleared when the user re-enables it."""
  accepted_history_days: NotRequired[int]
  """Widest transactions history window (whole days before date_to) this account's bank has ever ACCEPTED, stamped by
  the sync after each successful fetch (#2202)."""
