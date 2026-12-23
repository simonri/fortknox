"""The account-keyed reconciliation routes (src/app/api/reconciliation/accounts/**/route.ts), at their paths minus /api.

GET    /reconciliation/accounts                                         every account with an outside truth and its status
GET    /reconciliation/accounts/{accountKey}                            one account's bridge
GET    /reconciliation/accounts/{accountKey}/items                      its rows, bucketed and paginated
POST   /reconciliation/accounts/{accountKey}/items/{itemId}/ignore      ignore / restore one outside row
POST   /reconciliation/accounts/{accountKey}/links                      link pairs (dry_run for the preview)
DELETE /reconciliation/accounts/{accountKey}/links/{linkId}             clear one row's link
POST   /reconciliation/accounts/{accountKey}/residual                   book the remainder and link (bank only)
GET    /reconciliation/accounts/{accountKey}/signoff                    sign-off history
POST   /reconciliation/accounts/{accountKey}/signoff                    sign off through a date
POST   /reconciliation/accounts/{accountKey}/signoff/{signoffId}/reopen reopen a sign-off
"""

from typing import Annotated, Any, Literal

from fastapi import Request
from starlette.responses import Response

from api.common.error_messages import get_error_message
from api.common.invariants.iso_date import ISO_DATE_RE, is_iso_date_shaped
from api.common.invariants.uuid import is_uuid
from api.common.js_json import js_to_number, json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, regex, safe_parse, uuid
from api.reconciliation import accounts, actions, items, residual, signoff, signoff_store
from api.reconciliation.routing import error_response as _error
from api.reconciliation.routing import json_response as _json
from api.reconciliation.routing import router, search_param
from api.reconciliation.schemas import RECONCILIATION_ITEM_BUCKETS, ReconciliationLinksBodyFields, is_account_key
from api.skatteverket.service import SkattekontoLinkError

__all__ = ["router"]


def _bad_date(*values: str | None) -> bool:
  return any(v and not is_iso_date_shaped(v) for v in values)


def _js_number_param(raw: str | None, default: float) -> float:
  """`Number(searchParams.get(x) ?? default) || default`: NaN and 0 fall back to the default."""
  n = js_to_number(raw) if raw is not None else default
  return n if n and n == n else default


async def _optional_json(request: Request) -> tuple[Any, bool]:
  """`const text = await request.text(); body = text ? JSON.parse(text) : {}`: (body, ok)."""
  raw = (await request.body()).decode("utf-8", errors="replace").removeprefix("﻿")
  if not raw:
    return {}, True
  try:
    return json_parse(raw), True
  except (ValueError, RecursionError):
    return None, False


async def _required_json(request: Request) -> tuple[Any, bool]:
  """`await request.json()`: an empty or malformed body is refused."""
  raw = (await request.body()).decode("utf-8", errors="replace").removeprefix("﻿")
  try:
    return json_parse(raw), True
  except (ValueError, RecursionError):
    return None, False


def _skattekonto_error(err: SkattekontoLinkError) -> Response:
  return _error(get_error_message(err), 404 if err.code == "TRANSACTION_NOT_FOUND" else 400, code=err.code)


@router.get("/reconciliation/accounts", summary="Reconciliation accounts", response_model=None)
@with_route_context("reconciliation.accounts.list")
async def list_accounts(request: Request, ctx: RouteContext) -> Response:
  """The side list of the Avstämning page. ?date_from / ?date_to scope the bank bridge; ?with_status=false skips the
  per-account status reads."""
  date_from = search_param(request, "date_from") or None
  date_to = search_param(request, "date_to") or None
  if _bad_date(date_from, date_to):
    return _error("Ogiltigt datum", 400)
  found = await accounts.list_reconciliation_accounts(
    ctx.session, ctx.company_id, window_from=date_from, window_to=date_to, with_status=search_param(request, "with_status") != "false"
  )
  return _json({"data": {"accounts": found}})


@router.get("/reconciliation/accounts/{accountKey}", summary="One account's reconciliation status", response_model=None)
@with_route_context("reconciliation.accounts.status")
async def account_status(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """The bridge for one account (plus, for the skattekonto, the item buckets the page renders under it)."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  date_from = search_param(request, "date_from") or None
  date_to = search_param(request, "date_to") or None
  if _bad_date(date_from, date_to):
    return _error("Ogiltigt datum", 400)
  status = await accounts.get_account_status(ctx.session, ctx.company_id, accountKey, window_from=date_from, window_to=date_to)
  if not status:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": status})


@router.get("/reconciliation/accounts/{accountKey}/items", summary="One account's reconciliation rows", response_model=None)
@with_route_context("reconciliation.accounts.items")
async def account_items(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """?bucket, ?date_from, ?date_to, ?limit (default 50, at most 200), ?offset."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  bucket = search_param(request, "bucket")
  if bucket and bucket not in RECONCILIATION_ITEM_BUCKETS:
    return _error("Ogiltig bucket", 400)
  date_from = search_param(request, "date_from") or None
  date_to = search_param(request, "date_to") or None
  if _bad_date(date_from, date_to):
    return _error("Ogiltigt datum", 400)
  limit = min(_js_number_param(search_param(request, "limit"), 50), items.MAX_ITEMS_LIMIT)
  offset_raw = search_param(request, "offset")
  offset = max(0, _js_number_param(offset_raw, 0) if offset_raw is not None else 0)
  result = await items.list_account_items(
    ctx.session, ctx.company_id, accountKey, bucket=bucket or None, window_from=date_from, window_to=date_to, limit=limit, offset=offset
  )
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": result})


class _IgnoreBody(ZodModel):
  ignored: ZBool = OMIT


@router.post("/reconciliation/accounts/{accountKey}/items/{itemId}/ignore", summary="Ignore or restore one outside row", response_model=None)
@with_route_context("reconciliation.accounts.items.ignore", require_write=True)
async def ignore_item(request: Request, ctx: RouteContext, accountKey: str, itemId: str) -> Response:
  """Body { ignored: boolean } (default true; an empty body ignores)."""
  if not is_account_key(accountKey) or not is_uuid(itemId):
    return _error("Okänd rad", 404)
  body, ok = await _optional_json(request)
  if not ok:
    return _error("Ogiltig JSON", 400)
  parsed = safe_parse(_IgnoreBody, body)
  if not parsed.success or parsed.data is None:
    return _error("Ogiltig body", 400)
  ignored = parsed.data.ignored if parsed.data.ignored is not None else True
  try:
    result = await actions.set_item_ignored(ctx.session, ctx.company_id, accountKey, itemId, ignored, ctx.user.id)
  except SkattekontoLinkError as err:
    return _skattekonto_error(err)
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": result})


class _LinksBody(ReconciliationLinksBodyFields):
  dry_run: ZBool = OMIT
  # The page's "Koppla N föreslagna" floor for sum-matched sets (crm#1668); dashboard only, v1 and MCP keep
  # confidence_threshold alone.
  set_confidence_threshold: Annotated[ZNumber, gte(0), lte(1)] = OMIT


def _pairs_input(body: _LinksBody) -> dict[str, Any]:
  """The validated body without dry_run, as matchPairs takes it (keys the caller left out stay out)."""
  out: dict[str, Any] = {}
  if body.pairs is not None:
    out["pairs"] = [
      {
        "external_ids": list(p.external_ids),
        "journal_entry_ids": list(p.journal_entry_ids),
        **({"allocations": [{"journal_entry_id": a.journal_entry_id, "amount": a.amount} for a in p.allocations]} if p.allocations is not None else {}),
        **({"allow_remainder": p.allow_remainder} if p.allow_remainder is not None else {}),
      }
      for p in body.pairs
    ]
  if body.use_proposals is not None:
    out["use_proposals"] = body.use_proposals
  if body.confidence_threshold is not None:
    out["confidence_threshold"] = body.confidence_threshold
  if body.set_confidence_threshold is not None:
    out["set_confidence_threshold"] = body.set_confidence_threshold
  return out


@router.post("/reconciliation/accounts/{accountKey}/links", summary="Link outside rows to verifikat", response_model=None)
@with_route_context("reconciliation.accounts.links.create", require_write=True)
async def create_links(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """ "Koppla" and "Koppla N föreslagna": outside rows to existing verifikat (N:1), one bank transaction to several
  verifikat (1:N, with optional allocations), or, with no outside row, verifikat on a bank account that take each other
  out. A human clicked, so this applies directly (dry_run: true previews)."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  try:
    body = await validate_body(request, _LinksBody, log=ctx.log, operation="reconciliation.accounts.links.create")
  except ValidationFailed as failed:
    return failed.response
  result = await actions.match_pairs(ctx.session, ctx.company_id, ctx.user.id, accountKey, _pairs_input(body), dry_run=body.dry_run is True)
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": result.as_dict()})


@router.delete("/reconciliation/accounts/{accountKey}/links/{linkId}", summary="Clear one row's link", response_model=None)
@with_route_context("reconciliation.accounts.links.delete", require_write=True)
async def delete_link(ctx: RouteContext, accountKey: str, linkId: str) -> Response:
  """ "Koppla bort": clears the link on one outside row (linkId = the row id), or undoes verifikat settled against each
  other on a bank account (linkId = the settlement_id). The verifikat are untouched."""
  if not is_account_key(accountKey) or not is_uuid(linkId):
    return _error("Okänd koppling", 404)
  try:
    result = await actions.unmatch_link(ctx.session, ctx.company_id, ctx.user.id, accountKey, linkId)
  except SkattekontoLinkError as err:
    return _skattekonto_error(err)
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": result})


type _Uuid = Annotated[ZString, uuid()]


class _ResidualBody(ZodModel):
  external_ids: Annotated[list[_Uuid], min_len(1), max_len(50)]
  journal_entry_id: _Uuid
  kind: Literal["bank_fee", "rounding", "interest_income", "interest_expense"]
  entry_date: Annotated[ZString, regex(ISO_DATE_RE)] = OMIT
  description: Annotated[ZString, max_len(200)] = OMIT
  dry_run: ZBool = OMIT


@router.post("/reconciliation/accounts/{accountKey}/residual", summary="Book the remainder and link", response_model=None)
@with_route_context("reconciliation.accounts.residual", require_write=True)
async def book_residual(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """ "Bokför mellanskillnaden och koppla": books the remainder of a selection (bank rows vs one verifikat) as a bank
  fee / interest / rounding verifikat and links the selection. Bank accounts only."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  raw, ok = await _required_json(request)
  if not ok:
    return _error("Ogiltig JSON", 400)
  parsed = safe_parse(_ResidualBody, raw)
  if not parsed.success or parsed.data is None:
    return _error("Ogiltig body: external_ids, journal_entry_id och kind krävs", 400)
  body = parsed.data
  try:
    result = await residual.book_residual_and_link(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      accountKey,
      {
        "external_ids": list(body.external_ids),
        "journal_entry_id": body.journal_entry_id,
        "kind": body.kind,
        "entry_date": body.entry_date,
        "description": body.description,
      },
      dry_run=body.dry_run is True,
    )
  except residual.ReconciliationResidualError as err:
    status = 404 if err.code in ("RESIDUAL_ROWS_NOT_FOUND", "RESIDUAL_ENTRY_NOT_FOUND") else 400
    return _error(get_error_message(err), status, code=err.code)
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": result})


@router.get("/reconciliation/accounts/{accountKey}/signoff", summary="Sign-off history", response_model=None)
@with_route_context("reconciliation.accounts.signoff.list")
async def list_signoffs(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """Newest first (?include_reopened=1 to see reopened ones too, ?limit)."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  limit = min(_js_number_param(search_param(request, "limit"), 50), 200)
  found = await signoff_store.list_signoffs(
    ctx.session, ctx.company_id, accountKey, limit=int(limit), include_reopened=search_param(request, "include_reopened") == "1"
  )
  return _json({"data": {"signoffs": found}})


class _SignoffBody(ZodModel):
  through_date: Annotated[ZString, regex(ISO_DATE_RE)]
  note: Annotated[ZString, max_len(2000)] | None = OMIT
  force: ZBool = OMIT
  # Manual accounts without a system specification: the balance per the signer's underlag, ledger sign.
  external_balance: ZNumber | None = OMIT
  dry_run: ZBool = OMIT


def _signoff_error(err: signoff.ReconciliationSignoffError, *, with_details: bool) -> Response:
  status = 404 if err.code == "SIGNOFF_NOT_FOUND" else 409 if err.code == "SIGNOFF_RACE" else 400
  extra: dict[str, Any] = {"code": err.code}
  if with_details and err.details:
    extra["details"] = err.details
  return _error(get_error_message(err), status, **extra)


@router.post("/reconciliation/accounts/{accountKey}/signoff", summary="Sign off an account", response_model=None)
@with_route_context("reconciliation.accounts.signoff.create", require_write=True)
async def create_signoff(request: Request, ctx: RouteContext, accountKey: str) -> Response:
  """ "Markera som avstämd t.o.m. <datum>". Body { through_date, note?, force?, external_balance?, dry_run? }. Refused
  (400 + code, plus details.unexplained_difference on NOT_RECONCILED) unless reconciled through the date, or force +
  note."""
  if not is_account_key(accountKey):
    return _error("Okänt konto", 404)
  raw, ok = await _required_json(request)
  if not ok:
    return _error("Ogiltig JSON", 400)
  parsed = safe_parse(_SignoffBody, raw)
  if not parsed.success or parsed.data is None:
    return _error("Ogiltig body: through_date (ÅÅÅÅ-MM-DD) krävs", 400)
  body = parsed.data
  try:
    result = await signoff.sign_off_account(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      accountKey,
      {"through_date": body.through_date, "note": body.note, "force": body.force, "external_balance": body.external_balance},
      dry_run=body.dry_run is True,
    )
  except signoff.ReconciliationSignoffError as err:
    return _signoff_error(err, with_details=True)
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": result})


class _ReopenBody(ZodModel):
  reason: Annotated[ZString, max_len(2000)] | None = OMIT


@router.post("/reconciliation/accounts/{accountKey}/signoff/{signoffId}/reopen", summary="Reopen a sign-off", response_model=None)
@with_route_context("reconciliation.accounts.signoff.reopen", require_write=True)
async def reopen_signoff(request: Request, ctx: RouteContext, accountKey: str, signoffId: str) -> Response:
  """The undo of a sign-off: stamps it reopened (the row stays as history). Body { reason? }; an empty body is fine."""
  if not is_account_key(accountKey) or not is_uuid(signoffId):
    return _error("Okänd signering", 404)
  body, ok = await _optional_json(request)
  if not ok:
    return _error("Ogiltig JSON", 400)
  parsed = safe_parse(_ReopenBody, body)
  if not parsed.success or parsed.data is None:
    return _error("Ogiltig body", 400)
  try:
    result = await signoff.reopen_signoff(ctx.session, ctx.company_id, ctx.user.id, accountKey, signoffId, reason=parsed.data.reason)
  except signoff.ReconciliationSignoffError as err:
    return _signoff_error(err, with_details=False)
  if not result:
    return _error("Okänt konto för det här företaget", 404)
  return _json({"data": {"signoff": result}})
