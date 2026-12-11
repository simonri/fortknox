"""The bank side's answers to the reports' "which sign-offs stand?" (port of
src/lib/composition/reconciliation-signoffs.ts; contract api.reports.reconciliation_signoffs)."""

from api.reconciliation import schemas, signoff_store
from api.reports.reconciliation_signoffs import ReconciliationSignoffs

RECONCILIATION_SIGNOFFS = ReconciliationSignoffs(
  module="transactions",
  latest=lambda *args, **kwargs: signoff_store.get_latest_signoffs(*args, **kwargs),
  from_row=lambda row: signoff_store.map_signoff_row(row),
  bank_account_key=lambda cash_account_id: schemas.bank_account_key(cash_account_id),
)
