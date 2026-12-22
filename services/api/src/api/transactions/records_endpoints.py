"""Bank transaction list and record routes (ports of src/app/api/transactions/**, banking.api.02):

  GET    /transactions                                   the company's rows (unmatched/reconciled/ignored, account scope)
  POST   /transactions                                   a row typed in by hand
  DELETE /transactions/{id}                              delete a hand-typed unbooked row
  PATCH  /transactions/{id}                              edit the working title of an unbooked row
  POST   /transactions/{id}/refresh-exchange-rate        fill in a missing Riksbanken rate
  POST   /transactions/{id}/ignore                       take a row off the "to book" lists (no verifikat)
  DELETE /transactions/{id}/ignore                       bring it back
  POST   /transactions/{id}/uncategorize                 storno the row's verifikat and reset its categorization
  GET    /transactions/{id}/underlag                     the document behind the row, from either door, and its facts
  GET    /transactions/{id}/duplicate-payment-check      the verifikat (or set) that may already book the row
  POST   /transactions/batch-match-invoices              suggestion pointers for uncategorized income rows

Success shapes and failure envelopes are those of the TS routes.
"""

import contextlib
import re
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import engine
from api.bookkeeping.rows import pg_error_code, pg_row
from api.bookkeeping.service import bookkeeping_error_response
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import CreateTransactionSchema, UpdateTransactionTitleSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import get_error_entry
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.invoices import service as invoices
from api.onboarding import service as onboarding
from api.reconciliation import service as reconciliation
from api.transactions import manage
from api.transactions.endpoints import router as transactions_router
from api.transactions.ignore import set_transaction_ignored
from api.transactions.underlag_read import TransactionUnderlag, read_underlag_facts

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router

MAX_ROWS = 500
# The ignore pair answers its own 404 to a path id that is not a uuid, before it reads (with_route_context).
TRANSACTION_ID_PARAMS = {"transaction_id": "TX_CATEGORIZE_TX_NOT_FOUND"}
_CURRENCY = re.compile(r"^[A-Z]{3}$")


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _op_ctx(ctx: RouteContext) -> CashAccountOperationContext:
  return CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log)


async def _one(ctx: RouteContext, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()` / `.maybeSingle()` read: the row, or None on no row; a database error raises."""
  async with ctx.session.begin_nested():
    row = (await ctx.session.execute(text(sql), params)).mappings().first()
  return dict(row) if row else None


# ── GET/POST /transactions ─────────────────────────────────────────────────────────────────────────────────────────


@router.get("/transactions", summary="List bank transactions", response_model=None)
@with_route_context("transaction.list")
async def list_transactions(request: Request, ctx: RouteContext) -> Response:
  """The company's bank transactions, newest first, capped at 500 with `has_more`. `unmatched=true` keeps unbooked,
  non-ignored rows (and drops rows anchored only through transaction_voucher_links); `reconciled=true` keeps booked
  ones; `only_ignored=true` the ignored ones. `account_number` scopes to one cash account (its id, plus the
  unassigned rows for the primary), `currency` to a currency, `date_from`/`date_to` to a date range. Every row carries
  its transaction_voucher_links (journal_entry_id, role)."""
  params = request.query_params
  unmatched = params.get("unmatched") == "true"
  reconciled = params.get("reconciled") == "true"
  currency = params.get("currency") or None
  # currency is interpolated into the scope filter: anything but a 3-letter ISO code is refused.
  if currency and not _CURRENCY.fullmatch(currency):
    return JSONResponse({"error": "Ogiltig valutakod"}, status_code=400)
  date_from = params.get("date_from") or None
  date_to = params.get("date_to") or None
  only_ignored = params.get("only_ignored") == "true"
  account_number_param = params.get("account_number") or None

  derived_currency = currency
  cash_account_id: str | None = None
  # Only the primary account claims unassigned (NULL cash_account_id) rows.
  include_unassigned = True
  if account_number_param:
    try:
      cash_account = await _one(
        ctx,
        "SELECT id, currency, is_primary FROM cash_accounts WHERE company_id = :c AND ledger_account = :a",
        {"c": ctx.company_id, "a": account_number_param},
      )
    except DBAPIError:
      cash_account = None
    if cash_account:
      cash_account_id = str(cash_account["id"])
      include_unassigned = bool(cash_account["is_primary"])
      if not derived_currency and cash_account["currency"]:
        derived_currency = cash_account["currency"]

  where = ["t.company_id = :company_id"]
  sql_params: dict[str, Any] = {"company_id": ctx.company_id}
  # unmatched and reconciled are mutually exclusive: unmatched wins if both are set.
  if unmatched:
    where.append("t.journal_entry_id IS NULL")
    if not only_ignored:
      where.append("t.is_ignored = false")
  elif reconciled:
    where.append("t.journal_entry_id IS NOT NULL")
  if only_ignored:
    where.append("t.is_ignored = true")
  if cash_account_id or derived_currency:
    condition, scope_params = reconciliation.scope_transactions_to_account(cash_account_id, derived_currency or "SEK", include_unassigned, alias="t")
    where.append(condition)
    sql_params |= scope_params
  if date_from:
    where.append("t.date >= CAST(CAST(:date_from AS text) AS date)")
    sql_params["date_from"] = date_from
  if date_to:
    where.append("t.date <= CAST(CAST(:date_to AS text) AS date)")
    sql_params["date_to"] = date_to

  # One extra row tells the caller whether the result was truncated.
  sql = f"""
    SELECT t.id, t.date, t.description, t.amount, t.currency, t.amount_sek, t.exchange_rate, t.reference, t.journal_entry_id,
           t.reconciliation_method, t.is_ignored, t.cash_account_id,
           COALESCE((
             SELECT json_agg(json_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role) ORDER BY l.created_at, l.id)
             FROM transaction_voucher_links l WHERE l.transaction_id = t.id
           ), '[]'::json) AS transaction_voucher_links
    FROM transactions t
    WHERE {" AND ".join(where)}
    ORDER BY t.date DESC
    LIMIT {MAX_ROWS + 1}
  """
  try:
    async with ctx.session.begin_nested():
      rows = [pg_row(r) for r in (await ctx.session.execute(text(sql), sql_params)).mappings().all()]
  except DBAPIError as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)

  # has_more is decided on what the DB returned, before the junction filter below.
  has_more = len(rows) > MAX_ROWS
  # journal_entry_id IS NULL is only the first of the three "booked" anchors: a row bulk-booked into a
  # samlingsverifikat or split over several verifikat is anchored through transaction_voucher_links alone.
  if unmatched and rows:
    junction_linked = await reconciliation.fetch_junction_linked_tx_ids(ctx.session, ctx.company_id, [r["id"] for r in rows])
    if junction_linked:
      rows = [r for r in rows if r["id"] not in junction_linked]
  truncated = rows[:MAX_ROWS] if len(rows) > MAX_ROWS else rows
  return _json({"data": truncated, "has_more": has_more, "limit": MAX_ROWS})


@router.post("/transactions", summary="Create a bank transaction by hand", response_model=None)
@with_route_context("transaction.create", require_write=True)
async def create_transaction(request: Request, ctx: RouteContext) -> Response:
  """A bank transaction typed in by hand (the "Lägg till transaktion" form), validated server-side. A database
  refusal (e.g. the transactions_date_sane_range CHECK) is invalid input: 400 with the PG code."""
  try:
    body = zod_output(await validate_body(request, CreateTransactionSchema, log=ctx.log, operation="transaction.create"))
  except ValidationFailed as failed:
    return failed.response
  values = {
    "company_id": ctx.company_id,
    "user_id": ctx.user.id,
    "date": body["date"],
    "description": body["description"],
    "amount": body["amount"],
    "currency": body["currency"],
    "category": body.get("category") if body.get("category") is not None else "uncategorized",
    "is_business": None,
    "notes": body.get("notes") if body.get("notes") is not None else "",
  }
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text("""
              INSERT INTO transactions (company_id, user_id, date, description, amount, currency, category, is_business, notes)
              VALUES (:company_id, :user_id, CAST(CAST(:date AS text) AS date), :description, :amount, :currency, :category, :is_business, :notes)
              RETURNING *
            """),
            values,
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    return JSONResponse({"error": get_error_message(e), "code": pg_error_code(e), "type": "database_error"}, status_code=400)
  return _json({"data": pg_row(row)}, status_code=201)


# ── /transactions/{id} ─────────────────────────────────────────────────────────────────────────────────────────────


@router.delete("/transactions/{transaction_id}", summary="Delete a hand-typed transaction", response_model=None)
@with_route_context("transaction.delete", require_write=True)
async def delete_transaction(ctx: RouteContext, transaction_id: str) -> Response:
  """Delete an unbooked row the user typed in. Never a bank-synced or file-imported row (ignore those), never one
  with match history (api.transactions.manage, shared with the v1 door)."""
  outcome = await manage.delete_transaction(_op_ctx(ctx), transaction_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  return _json({"success": True})


@router.patch("/transactions/{transaction_id}", summary="Edit a transaction's title", response_model=None)
@with_route_context("transaction.updateTitle", require_write=True)
async def update_transaction_title(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Edit the title (description) of a row that is still a mutable staging label: not booked, not
  confirmed-matched. The bank's original title stays in original_description; passing it back restores the "not
  edited" tag (api.transactions.manage update_transaction)."""
  blocked = await onboarding.guard_sandbox(ctx.session, ctx.company_id)
  if blocked:
    return blocked
  try:
    body = await validate_body(request, UpdateTransactionTitleSchema, log=ctx.log, operation="transaction.updateTitle")
  except ValidationFailed as failed:
    return failed.response
  outcome = await manage.update_transaction(_op_ctx(ctx), transaction_id, {"description": body.description})
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  # Only what the client renders (data minimisation).
  data = outcome.data
  return _json({"data": {"id": data["id"], "description": data["description"], "title_edited_at": data["title_edited_at"]}})


@router.post("/transactions/{transaction_id}/refresh-exchange-rate", summary="Fill in a transaction's exchange rate", response_model=None)
@with_route_context("transaction.refreshExchangeRate", require_write=True)
async def refresh_exchange_rate(ctx: RouteContext, transaction_id: str) -> Response:
  """The Riksbanken rate and SEK amount of an unbooked foreign-currency row that lacks them. The sandbox never calls
  Riksbanken."""
  blocked = await onboarding.guard_sandbox(ctx.session, ctx.company_id)
  if blocked:
    return blocked
  outcome = await manage.refresh_transaction_exchange_rate(_op_ctx(ctx), transaction_id)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _json({"data": outcome.preview})
  return _json({"data": outcome.data["transaction"]})


# ── ignore ─────────────────────────────────────────────────────────────────────────────────────────────────────────


@router.post("/transactions/{transaction_id}/ignore", summary="Ignore a bank transaction", response_model=None)
@with_route_context("transaction.ignore", require_write=True, uuid_params=TRANSACTION_ID_PARAMS)
async def ignore_transaction(ctx: RouteContext, transaction_id: str) -> Response:
  """Take a row that is not an affärshändelse off the unmatched lists without a verifikation (ränteintäkter noise,
  PSD2 ghost rows). No verifikat is written, so a locked period does not block it (#1661). Refused once the row is
  booked through any anchor: /uncategorize (storno) is the way back then."""
  try:
    outcome = await set_transaction_ignored(ctx.session, ctx.company_id, transaction_id, True, user_id=ctx.user.id)
  except Exception as err:
    return JSONResponse({"error": get_error_message(err)}, status_code=500)
  if not outcome.ok:
    if outcome.status == 404:
      return JSONResponse({"error": "Transaction not found"}, status_code=404)
    entry = get_error_entry(outcome.code)
    return JSONResponse({"error": entry.message_sv if entry else "Transaktionen är redan bokförd."}, status_code=outcome.status)
  if not outcome.changed:
    return JSONResponse({"success": True, "already_ignored": True})
  return JSONResponse({"success": True})


@router.delete("/transactions/{transaction_id}/ignore", summary="Stop ignoring a bank transaction", response_model=None)
@with_route_context("transaction.unignore", require_write=True, uuid_params=TRANSACTION_ID_PARAMS)
async def unignore_transaction(ctx: RouteContext, transaction_id: str) -> Response:
  """Reverse an ignore: the row returns to the unmatched list. Nothing to storno, no verifikation was made."""
  try:
    outcome = await set_transaction_ignored(ctx.session, ctx.company_id, transaction_id, False)
  except Exception as err:
    return JSONResponse({"error": get_error_message(err)}, status_code=500)
  if not outcome.ok:
    return JSONResponse({"error": "Transaction not found"}, status_code=404)
  return JSONResponse({"success": True})


# ── uncategorize ───────────────────────────────────────────────────────────────────────────────────────────────────


@router.post("/transactions/{transaction_id}/uncategorize", summary="Uncategorize a booked transaction", response_model=None)
@with_route_context("transaction.uncategorize", require_write=True)
async def uncategorize_transaction(ctx: RouteContext, transaction_id: str) -> Response:
  """Storno the row's posted verifikat (never a delete) and reset is_business, category and journal_entry_id."""
  try:
    transaction = await _one(
      ctx, "SELECT id, journal_entry_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": ctx.company_id}
    )
  except DBAPIError:
    transaction = None
  if not transaction:
    return JSONResponse({"error": "Transaction not found"}, status_code=404)
  if not transaction["journal_entry_id"]:
    return JSONResponse({"error": "Transaction has no journal entry"}, status_code=400)

  try:
    entry = await _one(
      ctx, "SELECT id, status FROM journal_entries WHERE id = :id AND company_id = :c", {"id": transaction["journal_entry_id"], "c": ctx.company_id}
    )
  except DBAPIError:
    entry = None
  if not entry:
    return JSONResponse({"error": "Journal entry not found"}, status_code=400)
  if entry["status"] != "posted":
    return JSONResponse({"error": "Journal entry is not posted"}, status_code=400)

  # Storno reversal (legally compliant: never deletes).
  try:
    await engine.reverse_entry(ctx.session, ctx.company_id, ctx.user.id, str(transaction["journal_entry_id"]))
  except Exception as err:
    typed = bookkeeping_error_response(err)
    if typed:
      return typed
    return JSONResponse({"error": get_error_message(err, context="transaction")}, status_code=500)

  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("UPDATE transactions SET is_business = NULL, category = NULL, journal_entry_id = NULL WHERE id = CAST(:id AS uuid) AND company_id = :c"),
        {"id": transaction_id, "c": ctx.company_id},
      )
  except DBAPIError:
    return JSONResponse({"error": "Failed to reset transaction"}, status_code=500)
  return JSONResponse({"success": True})


# ── underlag ───────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/transactions/{transaction_id}/underlag", summary="The underlag behind a transaction", response_model=None)
@with_route_context("transaction.underlag.get")
async def transaction_underlag(ctx: RouteContext, transaction_id: str) -> Response:
  """The underlag a transaction has, from either door: the document pinned to the row (transactions.document_id) or
  the inbox item the matcher paired with it. Returns the document to show, where it came from, and the facts read
  off it: the inbox item's reading, or for a document that never went through the inbox its own extraction."""
  tx = await _one(ctx, "SELECT id, document_id FROM transactions WHERE company_id = :c AND id = CAST(:id AS uuid)", {"c": ctx.company_id, "id": transaction_id})
  if not tx:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  item = await _one(
    ctx,
    """
      SELECT id, document_id, extracted_data, kind_hint FROM invoice_inbox_items
      WHERE company_id = :c AND matched_transaction_id = CAST(:id AS uuid) ORDER BY created_at DESC LIMIT 1
    """,
    {"c": ctx.company_id, "id": transaction_id},
  )
  item_document_id = item["document_id"] if item else None
  document_id = tx["document_id"] or item_document_id
  source = "pinned" if tx["document_id"] else "matched" if item_document_id else None

  document: dict[str, Any] | None = None
  document_extraction: Any = None
  if document_id:
    doc = await _one(
      ctx,
      "SELECT id, file_name, mime_type, extracted_data FROM document_attachments WHERE company_id = :c AND id = :id",
      {"c": ctx.company_id, "id": document_id},
    )
    if doc:
      document_extraction = doc.pop("extracted_data")
      document = pg_row(doc)

  item_extraction = item["extracted_data"] if item else None
  facts = read_underlag_facts(item_extraction if item_extraction is not None else document_extraction)
  if facts and not facts["kind"] and item and item["kind_hint"]:
    facts["kind"] = item["kind_hint"]

  data: TransactionUnderlag = {
    "source": source,
    "document": document,  # type: ignore[typeddict-item]
    "inbox_item_id": str(item["id"]) if item else None,
    "facts": facts,
  }
  return _json({"data": data})


# ── duplicate-payment-check ────────────────────────────────────────────────────────────────────────────────────────


@router.get("/transactions/{transaction_id}/duplicate-payment-check", summary="Duplicate-payment pre-flight", response_model=None)
@with_route_context("transaction.duplicate_payment_check")
async def duplicate_payment_check(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """The verifikation that already books this bank row (`candidate`, 1:1) and the set of posted unlinked vouchers
  whose bank legs add up exactly to it (`candidate_set`), so the match dialogs can warn before a doomed submit. Same
  detectors as the match-invoice and match-batch pre-flights. `?side=supplier` asks for the supplier match's reading
  (skipClaimed, accounted#58), which the supplier match refuses with. Both fail open. The selected columns stay
  narrow: nothing here may leak description or counterparty fields (GDPR Art.5(1)(c))."""
  supplier_side = request.query_params.get("side") == "supplier"
  try:
    transaction = await _one(
      ctx,
      """
        SELECT id, date, amount, currency, amount_sek, exchange_rate, journal_entry_id, cash_account_id
        FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c
      """,
      {"id": transaction_id, "c": ctx.company_id},
    )
  except DBAPIError:
    transaction = None
  if not transaction:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", ctx.log, request_id=ctx.request_id)
  tx = pg_row(transaction)

  # Already linked: no possible duplicate to surface.
  if tx["journal_entry_id"]:
    return JSONResponse({"candidate": None, "candidate_set": None})

  candidate: Any = None
  try:
    candidate = await invoices.detect_duplicate_payment_voucher(
      ctx.session,
      {
        "companyId": str(ctx.company_id),
        "transactionId": transaction_id,
        "transactionDate": tx["date"],
        "transactionAmount": tx["amount"],
        "transactionCurrency": tx["currency"],
        "transactionAmountSek": tx["amount_sek"],
        "transactionExchangeRate": tx["exchange_rate"],
        # Scoped to the account the money landed on, like the set detector below: a 1686 row is never a duplicate of a
        # 1930 voucher.
        "cashAccountId": tx["cash_account_id"],
      },
      {"skipClaimed": supplier_side},
    )
  except Exception as err:
    ctx.log.warning("duplicate-payment-voucher detection failed", error=str(err))

  candidate_set: Any = None
  try:
    candidate_set = await invoices.detect_explaining_voucher_set_for_transaction(
      ctx.session,
      str(ctx.company_id),
      {
        "id": tx["id"],
        "date": tx["date"],
        "amount": tx["amount"],
        "currency": tx["currency"],
        "amount_sek": tx["amount_sek"],
        "exchange_rate": tx["exchange_rate"],
        "cash_account_id": tx["cash_account_id"],
        "journal_entry_id": None,
      },
    )
  except Exception as err:
    ctx.log.warning("explaining-voucher-set detection failed", error=str(err))

  return _json({"candidate": candidate, "candidate_set": candidate_set})


# ── batch-match-invoices ───────────────────────────────────────────────────────────────────────────────────────────


@router.post("/transactions/batch-match-invoices", summary="Suggest invoice matches for income rows", response_model=None)
@with_route_context("transaction.batch_match_invoices", require_write=True)
async def batch_match_invoices(ctx: RouteContext) -> Response:
  """Invoice matching for the 50 newest uncategorized income rows without a suggestion. Rows that match no invoice
  are tried against the open ROT/RUT payout requests (Skatteverkets utbetalning)."""
  try:
    async with ctx.session.begin_nested():
      transactions = [
        pg_row(r)
        for r in (
          await ctx.session.execute(
            text("""
              SELECT * FROM transactions
              WHERE company_id = :c AND is_business IS NULL AND amount > 0 AND potential_invoice_id IS NULL AND invoice_id IS NULL
              ORDER BY date DESC LIMIT 50
            """),
            {"c": ctx.company_id},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError:
    return JSONResponse({"error": "Failed to fetch transactions"}, status_code=500)

  # Open begäran, loaded once: the matcher is pure and the table is tiny.
  open_rot_rut_requests = await invoices.load_open_rot_rut_payout_requests(ctx.session, str(ctx.company_id))

  matched = 0
  matched_invoice_ids: set[str] = set()
  for tx in transactions:
    try:
      best_match = await invoices.get_best_invoice_match(ctx.session, str(ctx.company_id), tx, 0.50)
      if best_match and str(best_match["invoice"]["id"]) not in matched_invoice_ids:
        # The TS did not read this update's error: a failed write still counts.
        with contextlib.suppress(DBAPIError):
          async with ctx.session.begin_nested():
            await ctx.session.execute(
              text("UPDATE transactions SET potential_invoice_id = :inv WHERE id = :id AND company_id = :c"),
              {"inv": best_match["invoice"]["id"], "id": tx["id"], "c": ctx.company_id},
            )
        matched_invoice_ids.add(str(best_match["invoice"]["id"]))
        matched += 1
        continue

      if open_rot_rut_requests and not tx.get("potential_rot_rut_payout_request_id"):
        payout_match = invoices.find_rot_rut_payout_match(tx, open_rot_rut_requests)
        if payout_match:
          # A hint that never persisted must not drain the pool or count: a failed update raises.
          async with ctx.session.begin_nested():
            await ctx.session.execute(
              text("UPDATE transactions SET potential_rot_rut_payout_request_id = :r WHERE id = :id AND company_id = :c"),
              {"r": payout_match["request"]["id"], "id": tx["id"], "c": ctx.company_id},
            )
          # One payout per begäran: drain so a same-amount sibling can't claim it.
          open_rot_rut_requests = [r for r in open_rot_rut_requests if r["id"] != payout_match["request"]["id"]]
          matched += 1
    except Exception:
      continue

  return JSONResponse({"processed": len(transactions), "matched": matched})
