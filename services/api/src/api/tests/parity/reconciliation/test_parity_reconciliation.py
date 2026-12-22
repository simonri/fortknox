"""reconciliation.api.01's accounting outputs against Node (fixtures from docs/port/tools/parity/record_reconciliation.py).

- tryReconcileTransaction (src/lib/reconciliation/bank-reconciliation.ts): the pass, method and confidence the bank
  matcher gives a transaction against a pool of candidate lines, which GET /reconciliation/bank/unmatched-entries ranks
  by and POST /reconciliation/bank/run applies (through _greedy_match, one line at a time).
- findExactCoveringSet (src/lib/reconciliation/covering-set.ts, reconciliation.api.02, from
  record_reconciliation_api02.py): which candidates, taken together, sum exactly to a bank row to the öre (the
  doubles' Math.round(x * 100)), smallest set first, then closest in date, over a capped pool.
- bookResidualAndLink's dry run (src/lib/reconciliation/residual.ts, recorded through reconciliation_oracle.ts over
  in-memory tables): the would_book preview (transactions_total, entry_net, residual_amount after roundOre, the two
  lines per direction, the date and description fallbacks) and the ZERO / TOO_LARGE / DIRECTION refusals, computed
  by api.reconciliation.residual.residual_preview from the rows the oracle's reads served.
- autoReconcileTransactionForLinkedVoucher's candidate filter (bank-reconciliation.ts, reconciliation.api.02, from
  record_reconciliation_api02.py through reconciliation_oracle.ts#linkedVoucherPick): the one bank row a linked
  voucher's cash movement picks, compared in doubles at the 0.005 bound (100.01 against 100.005 is outside it).
- The reconciliation.api.02 figures, recorded through reconciliation_oracle.ts over in-memory tables
  (record_reconciliation_api02.py), summed in doubles as the TS sums them, with sub-öre and multi-line cases:
  getReconciliationStatus (every figure: the bank totals, gl_1930_*, difference, is_reconciled, the unmatched totals
  and unexplained_difference, with the opening-balance floor and the linked rows' window alignment),
  linkTransactionToVouchers' dry run (each voucher's net, the resolved slices and every refusal message), and
  gl-balance.ts' sumAccountBalance and findOpeningBalanceFloor.
- getSkattekontoReconciliationStatus' 1630 sums (src/lib/reconciliation/skattekonto-reconciliation.ts,
  reconciliation.api.03, record_reconciliation_api03.py through reconciliation_oracle.ts#skattekontoLedger over
  in-memory tables): each verifikat's net on 1630 (fetchLedgerEntries' per-line roundOre in doubles) as the
  unmatched_ledger lists it, and ledger_balance_before_start (the balance before the history start less
  sumLedgerAmountForEntries over the verifikat a row links from before it), on sub-öre multi-line verifikat.
"""

from decimal import Decimal
from typing import Any

from api.money import from_double, round_ore
from api.reconciliation.bank_reconciliation import (
  _is_in_window,
  floor_status_lines,
  ledger_line_amount_in,
  pick_voucher_link_transaction,
  reconciliation_status_figures,
  resolve_voucher_allocations,
  try_reconcile_transaction,
)
from api.reconciliation.covering_set import find_exact_covering_set
from api.reconciliation.gl_balance import net_debit_minus_credit, opening_balance_floor_of
from api.reconciliation.residual import ReconciliationResidualError, residual_preview
from api.reconciliation.skattekonto_reconciliation import net_ledger_lines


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


def _covering_set(target: Any, candidates: list[dict[str, Any]], options: dict[str, Any] | None = None) -> list[dict[str, Any]] | None:
  """The TS candidates (dateDistanceDays) as the port's mappings (date_distance_days); the chosen ones come back as
  passed."""
  ported = [{**cand, "date_distance_days": cand["dateDistanceDays"], "_index": i} for i, cand in enumerate(candidates)]
  opts = options or {}
  found = find_exact_covering_set(target, ported, max_size=opts.get("maxSize"), max_candidates=opts.get("maxCandidates"))
  return None if found is None else [candidates[f["_index"]] for f in found]


def test_find_exact_covering_set_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_covering_set, parity_fixture("reconciliation/find_exact_covering_set.expected.json.gz"))


def _linked_voucher_pick(cash_line: dict[str, Any], cash_currency: str, candidates: list[dict[str, Any]]) -> dict[str, Any]:
  """The row autoReconcileTransactionForLinkedVoucher would hand manualLink (the oracle records the id manualLink
  reads; that read then refuses, so the function's own result is always null there)."""
  movement = ledger_line_amount_in(cash_line, cash_currency)
  picked = None if movement is None else pick_voucher_link_transaction(movement, candidates)
  return {"picked": picked, "result": None}


def test_linked_voucher_pick_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_linked_voucher_pick, parity_fixture("reconciliation/linked_voucher_pick.expected.json.gz"))


# reconciliation.api.02's figures: each adapter answers the reads the TS made from the same in-memory tables, in the
# order the TS read them, and hands them to the pure part of the port.

_COMPANY = "company-1"
_LIVE = ("posted", "reversed")


def _status_lines(tables: dict[str, list[dict[str, Any]]], account: str) -> list[dict[str, Any]]:
  """The status read's ledger lines: posted + reversed entries' lines on the account in line id order, the entry's
  columns flattened onto each line as the SQL join returns them."""
  entries = {e["id"]: e for e in tables["journal_entries"] if e["company_id"] == _COMPANY and e["status"] in _LIVE}
  out = []
  for line in sorted(tables["journal_entry_lines"], key=lambda ln: ln["id"]):
    e = entries.get(line["journal_entry_id"])
    if e is None or line["account_number"] != account:
      continue
    out.append({**line, "entry_id": e["id"], "entry_date": e["entry_date"], "status": e["status"], "source_type": e["source_type"]})
  return out


def _reconciliation_status(tables: dict[str, list[dict[str, Any]]], currency: str) -> dict[str, Any]:
  txs = sorted((t for t in tables["transactions"] if t["company_id"] == _COMPANY and t["currency"] == currency), key=lambda t: t["id"])
  tx_ids = {t["id"] for t in txs}
  links = sorted(
    (lk for lk in tables["transaction_voucher_links"] if lk["company_id"] == _COMPANY and lk["transaction_id"] in tx_ids),
    key=lambda lk: 0 if (lk.get("role") or "bank_line") == "bank_line" else 1,
  )
  junction: dict[str, list[str]] = {}
  for lk in links:
    ids = junction.setdefault(lk["transaction_id"], [])
    if lk["journal_entry_id"] not in ids:
      ids.append(lk["journal_entry_id"])
  fetched = _status_lines(tables, "1930")
  effective_from, counted_lines = floor_status_lines(fetched, None)
  counted_tx = txs
  if effective_from:
    # alignLinkedTransactionsToWindow without a read bound: a linked row counts on the latest date of the live
    # verifikat with a line on the account it is linked to, any other row on its own date.
    known = {line["entry_id"]: line["entry_date"] for line in fetched}

    def anchor(t: dict[str, Any]) -> Any:
      ids = [*junction.get(t["id"], []), *([t["journal_entry_id"]] if t.get("journal_entry_id") else [])]
      dates = [known[i] for i in ids if i in known]
      return max(dates) if dates else t["date"]

    counted_tx = [t for t in txs if _is_in_window(anchor(t), effective_from, None)]
  return reconciliation_status_figures(counted_tx, junction, counted_lines, tables["rpc:get_account_gl_lines_for_matching"], currency)


def test_reconciliation_status_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_reconciliation_status, parity_fixture("reconciliation/reconciliation_status.expected.json.gz"))


def _link_split(tables: dict[str, list[dict[str, Any]]], transaction_id: str, allocations: list[dict[str, Any]]) -> dict[str, Any]:
  tx = next(t for t in tables["transactions"] if t["id"] == transaction_id)
  ids = [a["journal_entry_id"] for a in allocations]
  entry_by_id = {e["id"]: e for e in tables["journal_entries"] if e["company_id"] == _COMPANY and e["id"] in ids}
  lines = [ln for ln in sorted(tables["journal_entry_lines"], key=lambda ln: ln["id"]) if ln["journal_entry_id"] in ids and ln["account_number"] == "1930"]
  currency = tx["currency"] if isinstance(tx.get("currency"), str) and tx["currency"] else "SEK"
  return resolve_voucher_allocations(allocations, entry_by_id, lines, tx.get("amount"), currency, "1930")


def test_link_split_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_link_split, parity_fixture("reconciliation/link_split.expected.json.gz"))


def _gl_account_balance(tables: dict[str, list[dict[str, Any]]], account: str, options: dict[str, str]) -> Any:
  def keep(e: dict[str, Any]) -> bool:
    d = e["entry_date"]
    return (
      e["company_id"] == _COMPANY
      and e["status"] in _LIVE
      and (not options.get("cutoffDate") or d <= options["cutoffDate"])
      and (not options.get("fromDate") or d >= options["fromDate"])
      and (not options.get("beforeDate") or d < options["beforeDate"])
    )

  entries = {e["id"] for e in tables["journal_entries"] if keep(e)}
  rows = [ln for ln in sorted(tables["journal_entry_lines"], key=lambda ln: ln["id"]) if ln["journal_entry_id"] in entries and ln["account_number"] == account]
  return net_debit_minus_credit(rows)


def test_gl_account_balance_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_gl_account_balance, parity_fixture("reconciliation/gl_balance.expected.json.gz"))


def _opening_balance_floor(tables: dict[str, list[dict[str, Any]]], account: str, cutoff: str) -> dict[str, Any] | None:
  entries = {
    e["id"]: e
    for e in tables["journal_entries"]
    if e["company_id"] == _COMPANY and e["status"] == "posted" and e["source_type"] == "opening_balance" and e["entry_date"] <= cutoff
  }
  lines = [
    {**ln, "entry_id": ln["journal_entry_id"], "entry_date": entries[ln["journal_entry_id"]]["entry_date"]}
    for ln in sorted(tables["journal_entry_lines"], key=lambda ln: ln["id"])
    if ln["journal_entry_id"] in entries and ln["account_number"] == account
  ]
  if not lines:
    return None
  starts = {p["period_start"] for p in tables["fiscal_periods"] if p["company_id"] == _COMPANY}
  found = opening_balance_floor_of(lines, starts)
  return None if found is None else {"date": found.date, "amount": found.amount, "entryIds": found.entry_ids}


def test_opening_balance_floor_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_opening_balance_floor, parity_fixture("reconciliation/opening_balance_floor.expected.json.gz"))


def _skattekonto_ledger(tables: dict[str, list[dict[str, Any]]], today: str) -> dict[str, Any]:
  """The fixture's one Skatteverket row starts the history and links a verifikat dated before it; nothing is floored,
  proposed, linked inside the history or a storno pair, so every non-zero net in [start, today] is listed."""
  [row] = tables["skattekonto_transactions"]
  start = row["transaktionsdatum"]
  entries = {e["id"]: e for e in tables["journal_entries"] if e["company_id"] == _COMPANY and e["status"] in _LIVE}
  lines = [ln for ln in sorted(tables["journal_entry_lines"], key=lambda ln: ln["id"]) if ln["journal_entry_id"] in entries and ln["account_number"] == "1630"]
  in_history = [{**ln, **entries[ln["journal_entry_id"]]} for ln in lines if start <= entries[ln["journal_entry_id"]]["entry_date"] <= today]
  nets = net_ledger_lines(in_history)
  before_by_date = net_debit_minus_credit([ln for ln in lines if entries[ln["journal_entry_id"]]["entry_date"] < start])
  pre = entries.get(row["journal_entry_id"])
  # The linked row's own amount leaves the balance before the start, when its verifikat has a 1630 line at all.
  counted = pre and pre["status"] == "posted" and pre["entry_date"] < start and any(ln["journal_entry_id"] == pre["id"] for ln in lines)
  pre_total = Decimal(str(row["belopp_skatteverket"])) if counted else Decimal(0)
  return {
    "history_start": start,
    "ledger_balance_before_start": round_ore(before_by_date - pre_total),
    "unmatched_ledger": sorted([entry_id, e["amount"]] for entry_id, e in nets.items() if e["amount"] != 0),
  }


def test_skattekonto_ledger_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_skattekonto_ledger, parity_fixture("reconciliation/skattekonto_ledger.expected.json.gz"))
