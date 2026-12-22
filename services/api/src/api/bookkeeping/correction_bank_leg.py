"""A bank account as both rättelse paths read it (port of isBankLedgerAccount in
src/lib/core/bookkeeping/correction-bank-leg.ts; ported early by bookkeeping.delta.26 for the inline rättelse preview.
The rest of the file, the bank leg of a storno + rättelse, is bookkeeping.api.16's)."""

from collections.abc import Collection


def is_bank_ledger_account(account: str, cash_ledger_accounts: Collection[str]) -> bool:
  """The chart's kassa och bank class or the ledger account of one of the company's cash accounts (a payment
  provider's or the skattekonto's ledger outside that class)."""
  return account.startswith("19") or account in cash_ledger_accounts
