"""reconciliation.api.01's accounting outputs against Node (fixtures from docs/port/tools/parity/record_reconciliation.py).

- tryReconcileTransaction (src/lib/reconciliation/bank-reconciliation.ts): the pass, method and confidence the bank
  matcher gives a transaction against a pool of candidate lines, which GET /reconciliation/bank/unmatched-entries ranks
  by and POST /reconciliation/bank/run applies (through _greedy_match, one line at a time).
- bookResidualAndLink's dry run (src/lib/reconciliation/residual.ts, recorded through reconciliation_oracle.ts over
  in-memory tables): the would_book preview (transactions_total, entry_net, residual_amount after roundOre, the two
  lines per direction, the date and description fallbacks) and the ZERO / TOO_LARGE / DIRECTION refusals, computed
  by api.reconciliation.residual.residual_preview from the rows the oracle's reads served.
"""

from typing import Any

from api.money import from_double
from api.reconciliation.bank_reconciliation import try_reconcile_transaction
from api.reconciliation.residual import ReconciliationResidualError, residual_preview


def _match(*args: Any) -> dict[str, Any] | None:
  match = try_reconcile_transaction(*args)
  if match is None:
    return None
  # The port keeps confidence a float (the TS number); the harness compares numbers as Decimals.
  return {"transaction": match.transaction, "glLine": match.gl_line, "method": match.method, "confidence": from_double(match.confidence)}


def test_try_reconcile_transaction_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_match, parity_fixture("reconciliation/try_reconcile_transaction.expected.json.gz"))


def _residual_dry_run(tables: dict[str, list[dict[str, Any]]], company_id: str, account_key: str, input_: dict[str, Any]) -> dict[str, Any]:
  """What the oracle's reads answered (every case passes them), handed to the pure part of book_residual_and_link."""
  account = next(a for a in tables["cash_accounts"] if a["company_id"] == company_id)
  ids = list(dict.fromkeys(input_["external_ids"]))
  tx_rows = [t for t in tables["transactions"] if t["company_id"] == company_id and t["id"] in ids]
  entry = next(e for e in tables["journal_entries"] if e["id"] == input_["journal_entry_id"])
  try:
    preview = residual_preview(account_key, input_, account["ledger_account"], account.get("currency") or "SEK", tx_rows, entry, entry["lines"])
  except ReconciliationResidualError as refusal:
    return {"refused": {"code": refusal.code, "message": refusal.message}}
  return {"dry_run": True, "would_book": preview}


def test_residual_dry_run_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_residual_dry_run, parity_fixture("reconciliation/residual_dry_run.expected.json.gz"))
