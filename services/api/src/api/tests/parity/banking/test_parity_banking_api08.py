"""banking.api.08 against Accounted (fixtures from docs/port/tools/parity/record_banking_api08.py): external-id.ts'
reconcileStableExternalIds (with and without the bank's own ids) and stableExternalIdHead, and transaction-method.ts'
classifyTransactionMethod (ported early from banking.api.09 for the ingest pipeline)."""

from api.transactions.external_id import reconcile_stable_external_ids, stable_external_id_head
from api.transactions.transaction_method import classify_transaction_method


def test_reconcile_stable_external_ids_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(reconcile_stable_external_ids, parity_fixture("banking/reconcile_stable_external_ids.expected.json.gz"))


def test_reconcile_stable_external_ids_by_bank_id_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(reconcile_stable_external_ids, parity_fixture("banking/reconcile_stable_external_ids_bank_id.expected.json.gz"))


def test_stable_external_id_head_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(stable_external_id_head, parity_fixture("banking/stable_external_id_head.expected.json.gz"))


def test_classify_transaction_method_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(classify_transaction_method, parity_fixture("banking/classify_transaction_method.expected.json.gz"))
