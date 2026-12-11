"""The bank side's answer to the ledger's "how many bank lines are still unbooked?" (port of
src/lib/composition/unbooked-bank-lines.ts; contract api.bookkeeping.unbooked_bank_lines). The predicate itself is
api.transactions.unbooked's."""

from api.bookkeeping.unbooked_bank_lines import UnbookedBankLines
from api.transactions import unbooked

UNBOOKED_BANK_LINES = UnbookedBankLines(
  module="transactions",
  count=lambda *args, **kwargs: unbooked.count_unbooked_bank_transactions(*args, **kwargs),
)
