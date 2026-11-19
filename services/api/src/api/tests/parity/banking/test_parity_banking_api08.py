"""banking.api.08 against Accounted (fixtures from docs/port/tools/parity/record_banking_api08.py): external-id.ts'
reconcileStableExternalIds and shiftIsoDate, and transaction-method.ts' classifyTransactionMethod (ported early from
banking.api.09 for the ingest pipeline)."""

from api.transactions.external_id import reconcile_stable_external_ids, shift_iso_date
from api.transactions.transaction_method import classify_transaction_method


def test_reconcile_stable_external_ids_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(reconcile_stable_external_ids, parity_fixture("banking/reconcile_stable_external_ids.expected.json.gz"))


def test_shift_iso_date_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(shift_iso_date, parity_fixture("banking/shift_iso_date.expected.json.gz"))


def test_classify_transaction_method_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(classify_transaction_method, parity_fixture("banking/classify_transaction_method.expected.json.gz"))
