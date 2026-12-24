"""Skatteverket's skattekonto in BAS terms (port of src/lib/transactions/skattekonto-tax-accounts.ts, ported early by
banking.delta.11): the data the booking guard's skattekonto half (api.transactions.skattekonto_tax_double) judges a
kontering with. A payment to Skatteverket is not earmarked (SFL 62 kap. 11 §): the bank line touches only the
skattekonto account, and the liabilities below are cleared from the skattekontoutdrag."""

SKATTEKONTO_TAX_ACCOUNTS: frozenset[str] = frozenset({"2510", "2512", "2514", "2518", "2650", "2710", "2730", "2731", "2732"})
"""The accounts a skattekonto debit or credit clears that a bank line must never clear itself: skatteskulder and betald
F-skatt, the momsredovisning, personalskatt and the social avgifter. F-skatt in an enskild firma (2013) and a
momsfordran (1650) are left out: owner withdrawals and other receivables move them for reasons of their own."""

SKATTEKONTO_LEDGER_ACCOUNT_SET: tuple[str, ...] = ("1630", "2012")
"""The accounts the skattekonto may run on (SKATTEKONTO_LEDGER_ACCOUNTS of lib/skatteverket/skattekonto-account.ts), in
the TS Set's insertion order."""

# An aktiebolag's debiterad preliminärskatt was proposed on 2510 until migration 20261120150000 and on 2518 since.
_SAME_TAX_EVENT_ACCOUNTS: dict[str, tuple[str, ...]] = {"2510": ("2510", "2518"), "2518": ("2510", "2518")}


def same_tax_event_accounts(account: str) -> tuple[str, ...]:
  """The accounts that hold the same skattekonto event as `account` (itself included)."""
  return _SAME_TAX_EVENT_ACCOUNTS.get(account, (account,))
