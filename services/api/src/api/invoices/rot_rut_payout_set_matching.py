"""ROT/RUT payout SET matching: one bank row from Skatteverket that settles several open begäran at once (port of
src/lib/invoices/rot-rut-payout-set-matching.ts).

Skatteverket decides per begäran but pays out everything it decided that day in ONE transfer, so the bank row often
equals no single request and the 1:1 matcher (rot_rut_payout_matching) stays silent. The candidate here is the exact
covering set: 1..4 open begäran whose expected payouts (decided_total ?? requested_total) sum to the row to the öre.
The search is the reconciliation module's find_exact_covering_set; this module only decides what goes into the pool and
what comes out.

Same refusals as the 1:1 matcher: SEK income rows only, unmatchable requests never take part, and an ambiguous answer
(a second, different set of the same size that also closes the row) yields no suggestion: the amount alone cannot say
which begäran Skatteverket paid, and guessing would clear the wrong 1513 fordran. There is no fuzzy pass on purpose:
Skatteverket pays exactly the decided sums.

No hint column for a set: callers recompute it from the open pool (a handful of rows per company).
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.invoices.rot_rut_payout_matching import expected_rot_rut_payout_amount, is_matchable_rot_rut_payout_request, is_sek_income, mentions_skatteverket
from api.money import round_ore, to_double
from api.reconciliation.covering_set import find_exact_covering_set

# Largest set considered. Skatteverket rarely bundles more decisions per transfer.
DEFAULT_MAX_SET_SIZE = 4


def _to_pool[T: Mapping[str, Any]](requests: Sequence[T]) -> list[dict[str, Any]]:
  # No payout-date signal on a begäran: equal-size sets rank by amount, then id (find_exact_covering_set's own
  # deterministic order).
  return [
    {"id": request["id"], "amount": expected_rot_rut_payout_amount(request), "date_distance_days": 0, "request": request}
    for request in requests
    if is_matchable_rot_rut_payout_request(request)
  ]


def _search_set(target: Decimal, pool: list[dict[str, Any]], max_size: int) -> list[dict[str, Any]] | None:
  return find_exact_covering_set(target, pool, max_size=max_size, max_candidates=len(pool))


def find_rot_rut_payout_set_match[T: Mapping[str, Any]](
  transaction: Mapping[str, Any], open_requests: Sequence[T], options: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
  """The open begäran (1..maxSize of them) whose expected payouts sum to an income transaction, as {requests (largest
  first), total, confidence, matchMethod}, or None. `options.maxSize` caps the set (default 4). Pure: the caller loads
  the open requests once."""
  if not open_requests:
    return None
  if not is_sek_income(transaction):
    return None

  max_size_option = (options or {}).get("maxSize")
  max_size = max(1, DEFAULT_MAX_SET_SIZE if max_size_option is None else max_size_option)
  target = round_ore(to_double(transaction["amount"]))
  pool = _to_pool(open_requests)
  if not pool:
    return None

  best = _search_set(target, pool, max_size)
  if not best:
    return None

  # Ambiguity: any OTHER set of the same size that also closes the row must omit at least one member of `best`, so
  # dropping each member in turn and searching again finds it if it exists. Sizes below |best| cannot appear (the
  # search returns the smallest set first), so a hit is a genuine tie.
  for member in best:
    without = [entry for entry in pool if entry["id"] != member["id"]]
    if _search_set(target, without, len(best)):
      return None

  named = mentions_skatteverket(transaction)
  single = len(best) == 1
  total = 0.0
  for entry in best:
    total += to_double(entry["amount"])
  # A sum over several begäran is a weaker signal than one exact amount: one notch below the 1:1 ladder (0.95 / 0.85).
  if single:
    confidence, method = (0.95, "amount_skatteverket") if named else (0.85, "amount")
  else:
    confidence, method = (0.9, "amount_sum_skatteverket") if named else (0.8, "amount_sum")
  return {"requests": [entry["request"] for entry in best], "total": round_ore(total), "confidence": confidence, "matchMethod": method}


def match_transactions_to_rot_rut_payout_sets[T: Mapping[str, Any]](
  transactions: Sequence[Mapping[str, Any]], open_requests: Sequence[T], options: Mapping[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
  """Pair unbooked SEK income rows with the set of open begäran they settle, keyed by transaction id in walk order.
  Rows are walked in the order given (callers pass newest first); every set handed out drains the pool, mirroring the
  one-payout-per-begäran rule at bank ingest. Rows that are booked, already reviewed (is_business set) or carrying a
  persisted 1:1 hint (potential_rot_rut_payout_request_id) are skipped, and a hinted begäran leaves the pool, so a set
  never offers a request that another row is already about to settle."""
  out: dict[str, dict[str, Any]] = {}
  if not transactions or not open_requests:
    return out

  claimed = {tx.get("potential_rot_rut_payout_request_id") for tx in transactions if tx.get("potential_rot_rut_payout_request_id")}
  pool = [request for request in open_requests if request["id"] not in claimed]

  for tx in transactions:
    if not pool:
      break
    if tx.get("journal_entry_id"):
      continue
    if tx.get("is_business") is not None:
      continue
    if tx.get("potential_rot_rut_payout_request_id"):
      continue
    match = find_rot_rut_payout_set_match(tx, pool, options)
    if not match:
      continue
    out[tx["id"]] = match
    taken = {request["id"] for request in match["requests"]}
    pool = [request for request in pool if request["id"] not in taken]
  return out
