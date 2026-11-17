"""banking.api.02's early port of src/lib/transactions/link-journal-entry.ts against Accounted (fixture from
docs/port/tools/parity/record_banking_link_journal_entry.py, oracle banking_link_journal_entry_oracle.ts): the invoice
ledger update linking a same-currency bank line computes in doubles (invoice_ledger_update): newPaidAmount,
newRemaining (the stored remaining_amount, else total - paid; clamped at 0), isFullyPaid / newStatus, and the
invoice.paid event's paymentAmount.
"""

from api.transactions.link_journal_entry import invoice_ledger_update


def test_invoice_ledger_update_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(invoice_ledger_update, parity_fixture("banking/link_journal_entry_ledger.expected.json.gz"))
