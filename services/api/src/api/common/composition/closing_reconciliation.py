"""The bank side's answers to the ledger's "what did the reconciliation of each account hold at the balansdag?" (port of
src/lib/composition/closing-reconciliation.ts; contract api.reports.closing_reconciliation). The specification
providers are read when asked for, as the ledger read them."""

from api.reconciliation import accounts, attachments_store, manual_reconciliation
from api.reports.closing_reconciliation import ClosingReconciliation

CLOSING_RECONCILIATION = ClosingReconciliation(
  module="transactions",
  list_accounts=lambda *args, **kwargs: accounts.list_reconciliation_accounts(*args, **kwargs),
  balance_sheet_snapshot=lambda *args, **kwargs: manual_reconciliation.load_balance_sheet_snapshot(*args, **kwargs),
  specification_amounts=lambda *args, **kwargs: manual_reconciliation.load_specification_amounts(*args, **kwargs),
  specification_providers_source=lambda: manual_reconciliation.SPECIFICATION_PROVIDERS,
  attachment_rows_in_range=lambda *args, **kwargs: attachments_store.list_attachment_rows_in_range(*args, **kwargs),
)
