"""The bank reconciliation routes (src/app/api/reconciliation/bank/*/route.ts), at their paths minus /api.

POST   /reconciliation/bank/confirm-suggestions   confirm or reject the sweep's match suggestions
POST   /reconciliation/bank/link                  link a transaction to one verifikat, or split it over several
POST   /reconciliation/bank/run                   auto-reconcile one account, or sweep every account (all_accounts)
GET    /reconciliation/bank/status                the bank-vs-ledger status of one account
GET    /reconciliation/bank/unmatched-entries     match candidates, ranked for one transaction when asked

mark-opening-balance stays in api.reconciliation.endpoints with the account routes. Both modules share one router.
"""

import math
from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.cash_accounts import service as cash_accounts
from api.common.api_schemas.periods import BankLinkSchema, ConfirmJeSuggestionsSchema, RunReconciliationSchema
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db, suggestions, unattended_sweep
from api.reconciliation.routing import error_response as _error
from api.reconciliation.routing import json_response as _json
from api.reconciliation.routing import router, search_param

__all__ = ["router"]


@router.post("/reconciliation/bank/confirm-suggestions", summary="Confirm or reject bank match suggestions", response_model=None)
@with_route_context("reconciliation.bank.confirm_suggestions", require_write=True)
async def confirm_suggestions(request: Request, ctx: RouteContext) -> Response:
  """Bulk confirm (or reject) the journal-entry match suggestions the SIE reconciliation sweep wrote. Confirming links
  each transaction through the manual-link path with full revalidation per pair; stale pairs are skipped and
  reported rather than failing the batch."""
  try:
    body = await validate_body(request, ConfirmJeSuggestionsSchema, log=ctx.log, operation="reconciliation.bank.confirm_suggestions")
  except ValidationFailed as failed:
    return failed.response
  ids = [str(i) for i in body.transaction_ids]
  if body.action == "confirm":
    result = await suggestions.confirm_journal_entry_suggestions(ctx.session, ctx.company_id, ctx.user.id, ids)
  else:
    result = await suggestions.reject_journal_entry_suggestions(ctx.session, ctx.company_id, ctx.user.id, ids)
  # `message: s.message` with an undefined message drops the key in JSON.stringify.
  skipped = [{"transaction_id": s.transaction_id, "reason": s.reason, **({"message": s.message} if s.message is not None else {})} for s in result.skipped]
  return _json({"data": {"confirmed": result.confirmed, "rejected": result.rejected, "skipped": skipped}})


@router.post("/reconciliation/bank/link", summary="Link a bank transaction to verifikat", response_model=None)
@with_route_context("reconciliation.bank.link", require_write=True)
async def bank_link(request: Request, ctx: RouteContext) -> Response:
  """One verifikat: the plain link. Several (allocations): the 1:N split (#1553), all or nothing, slices summing to the
  transaction."""
  try:
    body = await validate_body(request, BankLinkSchema, log=ctx.log, operation="reconciliation.bank.link")
  except ValidationFailed as failed:
    return failed.response
  account_number = body.account_number or "1930"
  if body.journal_entry_id:
    result = await bank.manual_link(ctx.session, ctx.company_id, str(body.transaction_id), str(body.journal_entry_id), ctx.user.id, account_number)
  else:
    result = await bank.link_transaction_to_vouchers(
      ctx.session,
      ctx.company_id,
      str(body.transaction_id),
      [{"journal_entry_id": str(a.journal_entry_id), "amount": a.amount} for a in (body.allocations or [])],
      ctx.user.id,
      account_number,
    )
  if not result["success"]:
    return _error(result.get("error") or "", 400)
  allocations = result.get("allocations")
  return _json({"data": {"success": True, **({"allocations": allocations} if allocations is not None else {})}})


async def _cash_account_row(ctx: RouteContext, account_number: str, columns: str) -> dict[str, Any] | None:
  """`.from('cash_accounts').select(columns).eq('company_id', c).eq('ledger_account', n).maybeSingle()`."""
  found = await db.rows(
    ctx.session,
    f"SELECT {columns} FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND ledger_account = :acct",
    {"c": str(ctx.company_id), "acct": account_number},
  )
  return found[0] if len(found) == 1 else None


@router.post("/reconciliation/bank/run", summary="Run bank reconciliation", response_model=None)
@with_route_context("reconciliation.bank.run", require_write=True)
async def bank_run(request: Request, ctx: RouteContext) -> Response:
  """One account (default 1930), dry run or apply; or `all_accounts`, the per-account unattended sweep ("Kör matchning
  igen"), which has no preview form and so refuses dry_run, account_number, selected_matches and
  confidence_threshold rather than applying on a requested preview."""
  try:
    body = await validate_body(request, RunReconciliationSchema, log=ctx.log, operation="reconciliation.bank.run")
  except ValidationFailed as failed:
    return failed.response
  if body.all_accounts and (body.dry_run is not None or body.account_number or body.selected_matches is not None or body.confidence_threshold is not None):
    return _error("all_accounts kan inte kombineras med dry_run, account_number, selected_matches eller confidence_threshold", 400)
  date_from = str(body.date_from) if body.date_from else None
  date_to = str(body.date_to) if body.date_to else None
  if body.all_accounts:
    sweep = await unattended_sweep.run_unattended_reconciliation_sweep(ctx.session, ctx.company_id, ctx.user.id, date_from=date_from, date_to=date_to)
    return _json(
      {
        "data": {
          "applied": sweep.applied,
          "errors": sweep.errors,
          "suggested": sweep.suggested,
          "unmatched": sweep.unmatched,
          "skipped_below_threshold": sweep.skipped_below_threshold,
          "accounts": [{"account_number": a.account_number, "applied": a.applied, "suggested": a.suggested} for a in sweep.accounts],
        }
      }
    )

  account_number = body.account_number or "1930"
  # The default 1930 is exempt: without a row it falls back to currency-only scoping.
  cash_account = await _cash_account_row(ctx, account_number, "id, currency, is_primary")
  if not cash_account and account_number != "1930":
    return _error("Okänt kassakonto för det här företaget", 400)
  row = cash_account or {}
  selected = body.selected_matches
  dry_run = body.dry_run or False
  # A client-sent floor wins; a no-selection apply floors at the unattended 0.9 and persists the band as suggestions;
  # a reviewed selected_matches apply keeps the legacy no-floor behavior.
  if body.confidence_threshold is not None:
    threshold: float | None = float(body.confidence_threshold)
  else:
    threshold = None if selected is not None else bank.DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD
  result = await bank.run_reconciliation(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    date_from=date_from,
    date_to=date_to,
    account_number=account_number,
    currency=row.get("currency") or "SEK",
    cash_account_id=row.get("id"),
    include_unassigned=bool(row.get("is_primary")),
    dry_run=dry_run,
    apply_only=[{"transactionId": str(m.transaction_id), "journalEntryId": str(m.journal_entry_id)} for m in selected] if selected is not None else None,
    confidence_threshold=threshold,
    persist_suggestions=selected is None,
  )
  return _json(
    {
      "data": {
        "matches": [
          {
            "transaction_id": m.transaction.get("id"),
            "transaction_date": m.transaction.get("date"),
            "transaction_description": m.transaction.get("description"),
            "transaction_amount": m.transaction.get("amount"),
            "journal_entry_id": m.gl_line.get("journal_entry_id"),
            "voucher_number": m.gl_line.get("voucher_number"),
            "voucher_series": m.gl_line.get("voucher_series"),
            "entry_date": m.gl_line.get("entry_date"),
            "entry_description": m.gl_line.get("entry_description"),
            "method": m.method,
            "confidence": m.confidence,
          }
          for m in result.matches
        ],
        "applied": result.applied,
        "errors": result.errors,
        "suggested": result.suggested,
        "skipped_below_threshold": result.skipped_below_threshold,
        "dry_run": dry_run,
      }
    }
  )


@router.get("/reconciliation/bank/status", summary="Bank reconciliation status", response_model=None)
@with_route_context("reconciliation.bank.status")
async def bank_status(request: Request, ctx: RouteContext) -> Response:
  """?date_from, ?date_to, ?account_number (default 1930): the bank side vs the ledger, in the account's currency.
  Only the primary account claims unassigned rows."""
  date_from = search_param(request, "date_from") or None
  date_to = search_param(request, "date_to") or None
  account_number = search_param(request, "account_number") or "1930"
  cash_account = await _cash_account_row(ctx, account_number, "id, currency, is_primary")
  if not cash_account and account_number != "1930":
    return _error("Okänt kassakonto för det här företaget", 400)
  row = cash_account or {}
  status = await bank.get_reconciliation_status(
    ctx.session, ctx.company_id, date_from, date_to, account_number, row.get("currency") or "SEK", row.get("id"), bool(row.get("is_primary"))
  )
  return _json({"data": status})


@router.get("/reconciliation/bank/unmatched-entries", summary="Bank match candidates", response_model=None)
@with_route_context("reconciliation.bank.unmatched_entries")
async def unmatched_entries(request: Request, ctx: RouteContext) -> Response:
  """Candidate verifikat lines on a REGISTERED cash account (?account_number, default 1930, 400 otherwise; ?date_from,
  ?date_to; ?include_matched=true adds vouchers already settled here). With ?transaction_id the list is ranked for
  that bank transaction (no candidates when it does not resolve in the company), widened to the account's
  same-currency sibling ledgers the row may move to (#1643); a transaction in another currency, or lines the
  account's currency cannot express, come with a not_rankable_reason."""
  date_from = search_param(request, "date_from") or None
  date_to = search_param(request, "date_to") or None
  account_number = search_param(request, "account_number") or "1930"
  transaction_id = search_param(request, "transaction_id") or None
  include_matched = search_param(request, "include_matched") == "true"

  cash_account = await _cash_account_row(ctx, account_number, "id, currency, iban")
  if not cash_account:
    return _error("Okänt kassakonto för det här företaget", 400)
  account_currency = cash_account.get("currency") or "SEK"

  lines = await bank.fetch_gl_lines_for_matching(ctx.session, ctx.company_id, account_number, date_from, date_to, include_matched)
  if not transaction_id:
    return _json({"data": lines})

  own_iban = cash_accounts.normalize_iban(cash_account.get("iban"))
  sibling_info = await cash_accounts.describe_cash_account_siblings(ctx.session, ctx.company_id, cash_account["id"]) if own_iban else None
  if sibling_info and sibling_info.get("siblings"):
    ledgers = list(dict.fromkeys(r["ledger_account"] for r in sibling_info["siblings"] if cash_accounts.should_repoint_to_sibling(sibling_info, r)))
    if ledgers:
      merged = list(lines)
      seen = {line.get("line_id") for line in lines}
      for ledger in ledgers:
        for line in await bank.fetch_gl_lines_for_matching(ctx.session, ctx.company_id, ledger, date_from, date_to, include_matched):
          if line.get("line_id") in seen:
            continue
          seen.add(line.get("line_id"))
          merged.append(line)
      lines = merged

  tx = None
  if is_uuid(transaction_id):
    tx = await db.one(
      ctx.session,
      "SELECT id, amount, date, currency, reference FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": transaction_id, "c": str(ctx.company_id)},
    )
  if not tx:
    return _json({"data": []})
  if (tx.get("currency") or "SEK") != account_currency:
    return _json({"data": [], "not_rankable_reason": "transaction_currency_mismatch"})

  # The cash account's currency, never the transaction's, is the unit the lines are ranked in.
  rankable = [line for line in lines if bank.ledger_line_amount_in(line, account_currency) is not None]
  tx_ms = bank.epoch_ms(tx.get("date"))
  ranked: list[dict[str, Any]] = []
  for line in rankable:
    match = bank.try_reconcile_transaction(tx, [line], account_currency)
    ranked.append({**line, "confidence": match.confidence if match else 0})

  def distance(line: dict[str, Any]) -> float:
    d = abs(bank.epoch_ms(line.get("entry_date")) - tx_ms)
    return 0.0 if math.isnan(d) else d

  ranked.sort(key=lambda line: (-line["confidence"], distance(line)))
  if len(rankable) != len(lines):
    return _json({"data": ranked, "not_rankable_reason": "gl_lines_missing_currency_amount"})
  return _json({"data": ranked})
