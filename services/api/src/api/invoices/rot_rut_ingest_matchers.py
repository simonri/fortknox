"""Ingest matchers: Skatteverket's ROT/RUT payout for an income row of a new import, against the company's open begäran (port of
src/lib/invoices/rot-rut-ingest-matchers.ts, ported ahead by banking.delta.18).

rot-rut-payout: the one begäran whose expected payout equals the row, always a suggestion
(potential_rot_rut_payout_request_id): the match route books the 19xx/1513 voucher when it confirms. rot-rut-payout-set: no single
begäran equals the row, so Skatteverket may have bundled the beslut it paid that day into one transfer, the exact covering set
(#2239). A set has no hint column, but the row still skips the mapping engine and the begäran leave the pool.

Both read the same open begäran, once per batch. New rows only: a re-read never gets them.
"""

from typing import Any
from weakref import WeakKeyDictionary

from api.invoices.rot_rut_payout_candidates import load_open_rot_rut_payout_requests
from api.invoices.rot_rut_payout_matching import find_rot_rut_payout_match
from api.invoices.rot_rut_payout_set_matching import find_rot_rut_payout_set_match
from api.transactions.ingest_matcher import IngestBatch, IngestMatcher, IngestRow, MatchOutcome

# One read per batch, shared by both matchers, whichever prepares first.
_open_requests_by_batch: WeakKeyDictionary[IngestBatch, list[dict[str, Any]]] = WeakKeyDictionary()


async def _prepare(batch: IngestBatch) -> list[dict[str, Any]]:
  if batch not in _open_requests_by_batch:
    # Never raises: a failed read is an empty pool.
    _open_requests_by_batch[batch] = list(await load_open_rot_rut_payout_requests(batch.session, batch.company_id))
  return _open_requests_by_batch[batch]


def _unclaimed(batch: IngestBatch, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [request for request in requests if not batch.claims.has("rot_rut_request", request["id"])]


async def _match_one(batch: IngestBatch, requests: Any, row: IngestRow) -> MatchOutcome:
  open_ = _unclaimed(batch, requests)
  match = find_rot_rut_payout_match(row.tx, open_) if open_ else None
  if not match:
    return "none"
  request_id = match["request"]["id"]
  # A hint that never persisted must not claim the begäran or count as a match.
  hint_error = await batch.update_transaction(row.tx["id"], {"potential_rot_rut_payout_request_id": request_id})
  if hint_error is not None:
    raise RuntimeError(hint_error["message"])
  await batch.log_match(
    row.tx["id"],
    "auto_suggested",
    {"matchConfidence": match["confidence"], "matchMethod": match["matchMethod"], "newState": {"rot_rut_payout_request_id": request_id}},
  )
  batch.claims.add("rot_rut_request", request_id)
  batch.result["auto_matched_invoices"] += 1
  return "explained"


async def _match_set(batch: IngestBatch, requests: Any, row: IngestRow) -> MatchOutcome:
  open_ = _unclaimed(batch, requests)
  # A single begäran equal to the row is rot-rut-payout's to decide, even when its hint was refused: never offered as a set.
  if not open_ or find_rot_rut_payout_match(row.tx, open_):
    return "none"
  payout_set = find_rot_rut_payout_set_match(row.tx, open_)
  if not payout_set or len(payout_set["requests"]) <= 1:
    return "none"
  request_ids = [request["id"] for request in payout_set["requests"]]
  await batch.log_match(
    row.tx["id"],
    "auto_suggested",
    {"matchConfidence": payout_set["confidence"], "matchMethod": payout_set["matchMethod"], "newState": {"rot_rut_payout_request_ids": request_ids}},
  )
  for request_id in request_ids:
    batch.claims.add("rot_rut_request", request_id)
  batch.result["auto_matched_invoices"] += 1
  return "explained"


ROT_RUT_PAYOUT_INGEST_MATCHER = IngestMatcher(
  id="rot-rut-payout", order=330, module="invoicing", direction="income", on_reread=False, prepare=_prepare, match=_match_one
)

ROT_RUT_PAYOUT_SET_INGEST_MATCHER = IngestMatcher(
  id="rot-rut-payout-set", order=340, module="invoicing", direction="income", on_reread=False, prepare=_prepare, match=_match_set
)
