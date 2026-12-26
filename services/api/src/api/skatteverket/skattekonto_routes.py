"""The skattekonto page's routes (src/extensions/general/skatteverket/index.ts): the cached saldo, the company's rows, a sync on request,
and booking, matching or ignoring a row."""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypeGuard

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.common.dates import today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse
from api.common.logger import create_logger
from api.common.skatteverket_types import SkattekontoLedgerCoverInfo
from api.integrations.types import ExtensionContext
from api.reconciliation import db
from api.skatteverket import core_actions
from api.skatteverket.resolve_auth import NoReadAuth, resolve_read_auth
from api.skatteverket.route_support import json_answer, json_body, query_param, read_auth_failure_response, skv_action_failure_response
from api.skatteverket.service import resolve_skattekonto_account
from api.skatteverket.skattekonto_booking import SkattekontoBookingError, bokfor_skattekonto_transaction, bokfor_skattekonto_transactions_batch
from api.skatteverket.skattekonto_buckets import split_transactions
from api.skatteverket.skattekonto_ledger_guard import DUPLICATE_REASON_MAX_LENGTH, find_ledger_holding, normalise_duplicate_reason
from api.skatteverket.skattekonto_link import SkattekontoLinkError, error_text, set_skattekonto_row_ignored
from api.skatteverket.skattekonto_match import (
  MatchCandidate,
  SkattekontoMatchError,
  find_group_match_candidates,
  find_match_candidates,
  find_match_suggestions_bulk,
  match_skattekonto_to_entry,
  open_row,
)
from api.skatteverket.skattekonto_open_rows import read_skattekonto_opening_date
from api.skatteverket.skattekonto_rules import attach_booking_suggestions
from api.skatteverket.skattekonto_sync import SKATTEKONTO_BALANCE_SNAPSHOT_KEY, SKATTEKONTO_LAST_SYNCED_AT_KEY

log = create_logger("skatteverket")

MAX_BATCH_ROWS = 200
"""A full year of skattekonto events fits, and the drafting and committing stays inside a request's time."""

_VOUCHER_SERIES = re.compile(r"[A-Z]")

_BOOKING_STATUS = {
  "TRANSACTION_NOT_FOUND": 404,
  "ALREADY_BOOKED": 409,
  "ROW_IGNORED": 409,
  "LEDGER_TWIN_EXISTS": 409,
  "LEDGER_COVER_EXISTS": 409,
  "LEDGER_DIRECT_EXISTS": 409,
  "PERIOD_LOCKED": 423,
  "NO_COUNTER_ACCOUNT": 422,
}
_CANDIDATES_STATUS = {"TRANSACTION_NOT_FOUND": 404, "ALREADY_BOOKED": 409}
_GROUP_CANDIDATES_STATUS = _CANDIDATES_STATUS | {"ROW_IGNORED": 409}
_MATCH_STATUS = _GROUP_CANDIDATES_STATUS | {"ENTRY_NOT_FOUND": 404, "ENTRY_ALREADY_LINKED": 409}

_NO_TRANSACTION_ID = "Saknar transaktions-id"
_INVALID_JSON = "Ogiltig JSON i förfrågan."
_INVALID_BODY = "Ogiltig request body"
_REASON_MISSING = "Ange varför händelsen ska bokföras fast bokföringen redan innehåller den (duplicate_reason)."


def _refused(message: str, status: int = 400) -> Response:
  return JSONResponse({"error": message}, status)


def is_voucher_series(value: Any) -> bool:
  return isinstance(value, str) and _VOUCHER_SERIES.fullmatch(value) is not None


async def saldo(_request: Request, ctx: ExtensionContext) -> Response:
  """The snapshot the last sync cached. The page's "inte anslutet" keys off the 401; a connection that needs a new consent still shows
  its stale snapshot, since any member's token connects the company (#1673)."""
  resolved = await resolve_read_auth(ctx.session, ctx.company_id, requires="lasombud", user_id=ctx.user_id)
  if isinstance(resolved, NoReadAuth) and resolved.reason == "no_token":
    return read_auth_failure_response(resolved)
  snapshot = await ctx.settings.get(SKATTEKONTO_BALANCE_SNAPSHOT_KEY)
  fetched_at = datetime.fromtimestamp(float(snapshot["fetchedAt"]) / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z") if snapshot else None
  return json_answer(
    {
      "data": snapshot.get("saldo") if snapshot else None,
      "fetchedAt": fetched_at,
      "lastSyncedAt": await ctx.settings.get(SKATTEKONTO_LAST_SYNCED_AT_KEY),
    }
  )


async def _company_rows(ctx: ExtensionContext, from_: str | None) -> list[dict[str, Any]]:
  since = "AND transaktionsdatum >= CAST(CAST(:from_ AS text) AS date)" if from_ else ""
  return await db.rows(
    ctx.session,
    f"SELECT * FROM skattekonto_transactions WHERE company_id = CAST(:c AS uuid) {since} ORDER BY transaktionsdatum DESC, id",
    {"c": ctx.company_id} | ({"from_": from_} if from_ else {}),
  )


async def _opening_balance_date(ctx: ExtensionContext, account: str, today: str) -> str | None:
  try:
    async with ctx.session.begin_nested():
      return await read_skattekonto_opening_date(ctx.session, ctx.company_id, account=account, through=today)
  except Exception as err:
    log.warn("skattekonto opening balance read failed; every unbooked row shows as work", {"companyId": ctx.company_id, "error": error_text(err)})
    return None


async def list_transactions(request: Request, ctx: ExtensionContext) -> Response:
  """The company's rows in the page's buckets, each booked one with the verifikat it matches and what "Bokför" would do. An ignored row
  is always counted; `include_ignored` lists them too. An unbooked row dated before `opening_balance_date` is carried by the IB."""
  try:
    async with ctx.session.begin_nested():
      rows = await _company_rows(ctx, query_param(request, "from"))
      account = await resolve_skattekonto_account(ctx.session, ctx.company_id)
  except Exception as err:
    return _refused(error_text(err), 500)
  today = today_iso_stockholm()
  buckets = split_transactions(rows, today)
  booked = buckets["booked"]
  # Unreadable means no suggestion here: nothing is stored.
  matches = await find_match_suggestions_bulk(ctx.session, ctx.company_id, [open_row(row) for row in booked], account) or {}
  with_suggestions = await attach_booking_suggestions(ctx.session, ctx.company_id, booked, account)
  include_ignored = query_param(request, "include_ignored") in ("1", "true")
  data = {
    "booked": [{**row, "match_suggestion": matches[row["id"]].as_dict() if row["id"] in matches else None} for row in with_suggestions],
    "overdue": buckets["overdue"],
    "upcoming": buckets["upcoming"],
    "ignored_count": len(buckets["ignored"]),
    **({"ignored": buckets["ignored"]} if include_ignored else {}),
    "skattekonto_account": account,
    "opening_balance_date": await _opening_balance_date(ctx, account, today) if booked else None,
  }
  return json_answer({"data": data})


async def sync(_request: Request, ctx: ExtensionContext) -> Response:
  result = await core_actions.run_skattekonto_sync(ctx)
  return json_answer({"data": result["data"]}) if result["ok"] else skv_action_failure_response(result)


def _uuids(value: Any, fewest: int, most: int) -> TypeGuard[list[str]]:
  return isinstance(value, list) and fewest <= len(value) <= most and all(isinstance(item, str) and is_uuid(item) for item in value)


def _is_reason(value: Any) -> bool:
  return isinstance(value, str) and len(value) <= DUPLICATE_REASON_MAX_LENGTH


async def book_batch(request: Request, ctx: ExtensionContext) -> Response:
  """Draft and post each row; the inline single-row booking too. A row that fails is in the answer, never an error of the request."""
  try:
    body = await json_body(request)
  except ValueError:
    return _refused(_INVALID_JSON)
  fields = body if isinstance(body, dict) else {}
  valid = (
    _uuids(fields.get("ids"), 1, MAX_BATCH_ROWS)
    and ("voucher_series" not in fields or is_voucher_series(fields["voucher_series"]))
    and ("allow_duplicate_ids" not in fields or _uuids(fields["allow_duplicate_ids"], 0, MAX_BATCH_ROWS))
    and ("duplicate_reason" not in fields or _is_reason(fields["duplicate_reason"]))
  )
  if not valid:
    return _refused(f"Ogiltiga parametrar: ids måste vara en lista med 1-{MAX_BATCH_ROWS} transaktions-id.")
  allowed, reason = fields.get("allow_duplicate_ids") or [], fields.get("duplicate_reason")
  if allowed and not normalise_duplicate_reason(reason):
    return _refused(_REASON_MISSING)
  result = await bokfor_skattekonto_transactions_batch(
    ctx.session,
    ctx.company_id,
    ctx.user_id,
    list(dict.fromkeys(fields["ids"])),
    allow_duplicate_ids=allowed,
    duplicate_reason=reason,
    voucher_series=fields.get("voucher_series"),
  )
  return json_answer({"data": result})


def _booking_options(body: Any) -> dict[str, Any] | str:
  """The optional body of the single-row booking, or the sentence refusing it. Without one the guards stay on."""
  fields = body if isinstance(body, dict) else {}
  allow = fields.get("allow_duplicate", False)
  if not isinstance(allow, bool):
    return "Ogiltiga parametrar: allow_duplicate måste vara true eller false."
  if "duplicate_reason" in fields and not _is_reason(fields["duplicate_reason"]):
    return f"Ogiltiga parametrar: duplicate_reason måste vara en text på högst {DUPLICATE_REASON_MAX_LENGTH} tecken."
  if "voucher_series" in fields and not is_voucher_series(fields["voucher_series"]):
    return "Ogiltiga parametrar: voucher_series måste vara en bokstav A-Z."
  reason = normalise_duplicate_reason(fields.get("duplicate_reason")) if allow else None
  if allow and not reason:
    return _REASON_MISSING
  return {"voucher_series": fields.get("voucher_series"), "duplicate_reason": reason}


async def book_transaction(request: Request, ctx: ExtensionContext) -> Response:
  """One row as a draft verifikat the user reviews and posts."""
  transaction_id = query_param(request, "_id")
  if not transaction_id:
    return _refused(_NO_TRANSACTION_ID)
  raw = await request.body()
  try:
    options = _booking_options(json_parse(raw) if raw.strip() else None)
  except ValueError:
    return _refused(_INVALID_JSON)
  if isinstance(options, str):
    return _refused(options)
  try:
    entry = await bokfor_skattekonto_transaction(ctx.session, ctx.company_id, ctx.user_id, transaction_id, **options)
  except SkattekontoBookingError as err:
    return json_answer({"error": err.message, "code": err.code, **err.holders}, _BOOKING_STATUS.get(err.code, 400))
  return json_answer({"data": {"entry": entry}})


async def _cover_for_rows(ctx: ExtensionContext, ids: Sequence[str]) -> SkattekontoLedgerCoverInfo | None:
  """When no verifikat matches rows the ledger already holds, what holds them. The answer only explains the empty list, so a holding that
  cannot be read is left out."""
  try:
    async with ctx.session.begin_nested():
      holding = await find_ledger_holding(ctx.session, ctx.company_id)
  except Exception:
    return None
  return holding.hold_of_all(ids) if holding else None


async def _candidates_answer(ctx: ExtensionContext, candidates: Sequence[MatchCandidate], ids: Sequence[str]) -> Response:
  cover = None if candidates else await _cover_for_rows(ctx, ids)
  return json_answer({"data": {"candidates": [candidate.as_dict() for candidate in candidates], **({"ledger_cover": cover} if cover else {})}})


def _match_refused(err: SkattekontoMatchError, statuses: Mapping[str, int], otherwise: int) -> Response:
  return JSONResponse({"error": err.message, "code": err.code}, statuses.get(err.code, otherwise))


async def match_candidates(request: Request, ctx: ExtensionContext) -> Response:
  transaction_id = query_param(request, "_id")
  if not transaction_id:
    return _refused(_NO_TRANSACTION_ID)
  try:
    candidates = await find_match_candidates(ctx.session, ctx.company_id, transaction_id)
  except SkattekontoMatchError as err:
    return _match_refused(err, _CANDIDATES_STATUS, 400)
  return await _candidates_answer(ctx, candidates, [transaction_id])


async def group_match_candidates(request: Request, ctx: ExtensionContext) -> Response:
  """Candidates for the rows the user ticked together. Linking one is POST /:id/match with also_transaction_ids."""
  try:
    body = await json_body(request)
  except ValueError:
    return _refused(_INVALID_JSON)
  ids = body.get("transaction_ids") if isinstance(body, dict) else None
  if not _uuids(ids, 2, 50):
    return _refused("Ogiltiga parametrar: transaction_ids måste vara en lista med 2-50 transaktions-id.")
  try:
    candidates = await find_group_match_candidates(ctx.session, ctx.company_id, ids)
  except SkattekontoMatchError as err:
    return _match_refused(err, _GROUP_CANDIDATES_STATUS, 422)
  return await _candidates_answer(ctx, candidates, ids)


async def match_transaction(request: Request, ctx: ExtensionContext) -> Response:
  """Link the row, and the others of a combined candidate, to a verifikat that already books it."""
  transaction_id = query_param(request, "_id")
  if not transaction_id:
    return _refused(_NO_TRANSACTION_ID)
  try:
    body = await json_body(request)
  except ValueError:
    return _refused(_INVALID_BODY)
  fields = body if isinstance(body, dict) else {}
  entry_id, also = fields.get("journal_entry_id"), fields.get("also_transaction_ids", [])
  if not isinstance(entry_id, str) or not entry_id:
    return _refused("Saknar journal_entry_id")
  if not isinstance(also, list) or len(also) > 49 or not all(isinstance(other, str) and other for other in also):
    return _refused("also_transaction_ids måste vara en lista med högst 49 transaktions-id.")
  try:
    await match_skattekonto_to_entry(ctx.session, ctx.company_id, transaction_id, entry_id, also)
  except SkattekontoMatchError as err:
    return _match_refused(err, _MATCH_STATUS, 422)
  return JSONResponse({"data": {"ok": True}})


async def ignore_transaction(request: Request, ctx: ExtensionContext) -> Response:
  """Take an unbookable row off the work list, or put it back. A row mirrors Skatteverket's and is never deleted."""
  transaction_id = query_param(request, "_id")
  if not transaction_id:
    return _refused(_NO_TRANSACTION_ID)
  try:
    body = await json_body(request)
  except ValueError:
    return _refused(_INVALID_BODY)
  ignored = body.get("is_ignored") if isinstance(body, dict) else None
  if not isinstance(ignored, bool):
    return _refused("is_ignored måste vara true eller false")
  try:
    await set_skattekonto_row_ignored(ctx.session, ctx.company_id, transaction_id, ignored)
  except SkattekontoLinkError as err:
    return _refused(err.message, {"TRANSACTION_NOT_FOUND": 404, "ALREADY_BOOKED": 409}.get(err.code, 500))
  return JSONResponse({"data": {"ok": True, "is_ignored": ignored}})
