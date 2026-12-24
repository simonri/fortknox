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
  GET    /transactions/{id}/parts                        the row's Bankgirot split with the invoice suggested for each part
  GET    /transactions/{id}/duplicate-payment-check      the verifikat (or set) that may already book the row

Success shapes and failure envelopes are those of the TS routes.
"""

import re
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping import posting_port
from api.bookkeeping.bank_line_business_events import bank_line_storno_business_event
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_error_code, pg_row
from api.bookkeeping.service import bookkeeping_error_response
from api.cash_accounts import service as cash_accounts
from api.cash_accounts.manage import CashAccountOperationContext
from api.common.api_schemas.banking import CreateTransactionSchema, UpdateTransactionTitleSchema
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.invariants.iso_date import is_sane_date_string
from api.common.invariants.uuid import is_uuid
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
from api.transactions.parts_read import batch_allocations_from_parts, read_transaction_parts
from api.transactions.text_search import transaction_text_search_filter
from api.transactions.underlag_read import TransactionUnderlag, read_underlag_facts

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router

MAX_ROWS = 500
# The ignore pair answers its own 404 to a path id that is not a uuid, before it reads (with_route_context).
TRANSACTION_ID_PARAMS = {"transaction_id": "TX_CATEGORIZE_TX_NOT_FOUND"}
# transactions.potential_match_method of a row whose split ingest suggested in full (src/lib/transactions/part-suggestions.ts).
BANKGIRO_SPLIT_METHOD = "bankgiro_split"
_CURRENCY = re.compile(r"^[A-Z]{3}$")

_LIST_COLUMNS = """t.id, t.date, t.description, t.merchant_name, t.amount, t.currency, t.amount_sek, t.exchange_rate, t.reference,
      t.journal_entry_id, t.reconciliation_method, t.is_ignored, t.cash_account_id, t.document_id"""
# An open row also answers what the matcher pointed it at, so a list of open work can name the suggestion beside the row.
_OPEN_ROW_COLUMNS = """t.is_business, t.invoice_id, t.supplier_invoice_id, t.potential_invoice_id, t.potential_supplier_invoice_id,
      t.potential_rot_rut_payout_request_id, t.potential_journal_entry_id"""
_VOUCHER_LINKS = """COALESCE((
        SELECT json_agg(json_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role) ORDER BY l.created_at, l.id)
        FROM transaction_voucher_links l WHERE l.transaction_id = t.id
      ), '[]'::json) AS transaction_voucher_links"""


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
  """The company's bank transactions, newest first, capped at 500 with `has_more`. `unmatched=true` answers the open rows
  (open_bank_rows: unbooked through every anchor, not ignored, not private); `reconciled=true` keeps booked ones;
  `only_ignored=true` the ignored ones. `account_number` scopes to one cash account (its id, plus the unassigned rows
  for the primary), `currency` to a currency, `date_from`/`date_to` to a date range; `q` searches description and
  merchant. An open row carries what the matcher pointed it at, every other its transaction_voucher_links
  (journal_entry_id, role). When there is more, `next` is the cursor of the following page, sent back as `after_date`
  and `after_id`."""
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
  text_filter = transaction_text_search_filter(params.get("q") or "")
  account_number_param = params.get("account_number") or None
  after_date = params.get("after_date")
  after_id = params.get("after_id")
  if (after_date is not None or after_id is not None) and not (after_date and is_sane_date_string(after_date) and is_uuid(after_id)):
    return JSONResponse({"error": "Ogiltig fortsättning: after_date (ÅÅÅÅ-MM-DD) och after_id anges tillsammans"}, status_code=400)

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

  # The open rows are open_bank_rows, ignored and private ones left out. Every other mode reads the table, with the
  # junction so a caller can tell a row split over several verifikat (journal_entry_id NULL, #1553) from an unbooked one.
  open_rows = unmatched and not only_ignored
  where = ["t.company_id = :company_id"]
  sql_params: dict[str, Any] = {"company_id": ctx.company_id}
  # unmatched and reconciled are mutually exclusive: unmatched wins if both are set.
  if not unmatched and reconciled:
    where.append("EXISTS (SELECT 1 FROM bank_row_anchors a WHERE a.company_id = t.company_id AND a.transaction_id = t.id)")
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
  if text_filter:
    condition, search_params = text_filter
    where.append(condition)
    sql_params |= search_params
  # Keyset, not offset: a row booked between two pages moves no other row past the caller.
  if after_date and after_id:
    after = "CAST(CAST(:after_date AS text) AS date)"
    where.append(f"(t.date < {after} OR (t.date = {after} AND t.id > CAST(:after_id AS uuid)))")
    sql_params |= {"after_date": after_date, "after_id": after_id}

  # Newest first, then id, so the order is total and a page continues exactly where the one before ended. One extra row
  # tells the caller whether the result was truncated.
  sql = f"""
    SELECT {_LIST_COLUMNS}, {_OPEN_ROW_COLUMNS if open_rows else _VOUCHER_LINKS}
    FROM {"open_bank_rows" if open_rows else "transactions"} t
    WHERE {" AND ".join(where)}
    ORDER BY t.date DESC, t.id ASC
    LIMIT {MAX_ROWS + 1}
  """
  try:
    async with ctx.session.begin_nested():
      rows = [pg_row(r) for r in (await ctx.session.execute(text(sql), sql_params)).mappings().all()]
  except DBAPIError as e:
    return JSONResponse({"error": get_error_message(e)}, status_code=500)

  has_more = len(rows) > MAX_ROWS
  truncated = rows[:MAX_ROWS]
  # Where the next page starts, sent back as after_date and after_id.
  next_page = {"after_date": truncated[-1]["date"], "after_id": truncated[-1]["id"]} if has_more else None
  return _json({"data": truncated, "has_more": has_more, "limit": MAX_ROWS, "next": next_page})


@router.post("/transactions", summary="Create a bank transaction by hand", response_model=None)
@with_route_context("transaction.create", require_write=True)
async def create_transaction(request: Request, ctx: RouteContext) -> Response:
  """A bank transaction typed in by hand (the "Lägg till transaktion" form), validated server-side. A database
  refusal (e.g. the transactions_date_sane_range CHECK) is invalid input: 400 with the PG code."""
  try:
    body = zod_output(await validate_body(request, CreateTransactionSchema, log=ctx.log, operation="transaction.create"))
  except ValidationFailed as failed:
    return failed.response
  # The form names no bank account: the row takes the company's default account in its currency, the rule the MCP and v1
  # ingest doors use (crm#1171). Stored unbound it dropped out of every per-account view.
  default_account = await cash_accounts.resolve_default_cash_account(ctx.session, ctx.company_id, body["currency"])
  values = {
    "company_id": ctx.company_id,
    "user_id": ctx.user.id,
    "cash_account_id": default_account["id"] if default_account else None,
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
              INSERT INTO transactions (company_id, user_id, cash_account_id, date, description, amount, currency, category, is_business, notes)
              VALUES (:company_id, :user_id, CAST(:cash_account_id AS uuid), CAST(CAST(:date AS text) AS date),
                      :description, :amount, :currency, :category, :is_business, :notes)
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

  # Storno reversal (legally compliant: never deletes), through the posting port: while POSTING_EVENTS is on, it records
  # ledger.storno of the bank line, which the person asked for (user_created), dated the day.
  try:
    await posting_port.reverse_journal_entry(
      ctx.session,
      ctx.company_id,
      ctx.user.id,
      entry_id=str(transaction["journal_entry_id"]),
      event=lambda: bank_line_storno_business_event(transaction_id, today_iso_stockholm(), link_basis_columns("user_created")),
    )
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
  off it: the inbox item's reading, or for a document that never went through the inbox its own extraction. The row
  itself (date, text, amount) comes with it, for the review of a samlingsverifikat, which holds only its rows' ids."""
  tx = await _one(
    ctx,
    """
      SELECT id, document_id, date, description, merchant_name, amount, currency FROM transactions
      WHERE company_id = :c AND id = CAST(:id AS uuid)
    """,
    {"c": ctx.company_id, "id": transaction_id},
  )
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

  row = pg_row(tx)
  data: TransactionUnderlag = {
    "source": source,
    "document": document,  # type: ignore[typeddict-item]
    "inbox_item_id": str(item["id"]) if item else None,
    "facts": facts,
    "row": {
      "date": row["date"],
      # The text the proposals name a bank row by (the counterparty, else the title).
      "text": row["merchant_name"] or row["description"] or None,
      "amount": row["amount"],
      # NULL is the legacy spelling of the column default.
      "currency": row["currency"] if row["currency"] is not None else "SEK",
    },
  }
  return _json({"data": data})


# ── parts ──────────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/transactions/{transaction_id}/parts", summary="The Bankgirot split of a bank row", response_model=None)
@with_route_context("transaction.parts.get")
async def transaction_parts(ctx: RouteContext, transaction_id: str) -> Response:
  """The Bankgirot split of a bank row (bank_transaction_parts): one part per payer or payee with the open invoice
  ingest suggested for it (number, counterparty, what is left to pay), so the drawer can list the split and prefill the
  batch allocation from it. Empty for a row without a split."""
  tx = await _one(
    ctx,
    "SELECT id, potential_match_method FROM transactions WHERE company_id = :c AND id = CAST(:id AS uuid)",
    {"c": ctx.company_id, "id": transaction_id},
  )
  if not tx:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  parts = await read_transaction_parts(ctx.session, ctx.company_id, transaction_id)
  allocations = None
  if tx["potential_match_method"] == BANKGIRO_SPLIT_METHOD:
    suggested = [(p["amount"], p["suggested_invoice"]) for p in parts]
    allocations = batch_allocations_from_parts(
      [
        {
          "amount": amount,
          "suggested_invoice_id": s["invoice_id"] if s and s["kind"] == "customer_invoice" else None,
          "suggested_supplier_invoice_id": s["invoice_id"] if s and s["kind"] == "supplier_invoice" else None,
        }
        for amount, s in suggested
      ]
    )
  return _json({"data": {"parts": parts, "batch_suggestion": {"allocations": allocations} if allocations else None}})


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
