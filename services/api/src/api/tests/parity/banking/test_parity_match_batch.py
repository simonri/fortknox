"""banking.api.02's early port of src/lib/transactions/match-batch.ts against Accounted (fixture from
docs/port/tools/parity/record_banking_match_batch.py, oracle banking_match_batch_oracle.ts): the allocation total
check before the RPC, summed in doubles and rounded with roundOre, against |transaction.amount| with 0.005 tolerance
(allocation_total_gate), its refusal code and the details' amounts.
"""

from api.transactions.match_batch import allocation_total_gate


def test_allocation_total_gate_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(allocation_total_gate, parity_fixture("banking/match_batch_allocation_total.expected.json.gz"))
