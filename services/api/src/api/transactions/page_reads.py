"""The browser reads of Accounted's transactions page and its components (banking.web.02 and the web.03-06 files it
ports early), which ran through supabase-js on the company's rows. Each route answers what the PostgREST query
handed back, scoped to the active company as the RLS policy scoped it.

- GET /bank-connections/status: BankSyncStatusChip's `bank_connections.select('id, status, last_synced_at,
  consent_expires, aggregator, accounts_data')`.

A failed read answers 500 with the error, and the component treats any failure the way it treated `error`.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.journal_entry_references import get_invoice_references_for_journal_entries
from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.invariants.uuid import is_uuid
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import js_trim
from api.invoices.service import MATCHABLE_INVOICE_STATUSES, MATCHABLE_SUPPLIER_INVOICE_STATUSES, OPEN_ROT_RUT_PAYOUT_STATUSES
from api.transactions.endpoints import router as transactions_router
from api.transactions.giro_register import load_giro_register_source
from api.transactions.salary_run_payouts import find_salary_run_payouts

router = transactions_router  # registers on the module's one router


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


@router.get("/bank-connections/status", summary="The company's bank connections for the sync chip", response_model=None)
@with_route_context("bank_connection.status")
async def bank_connection_status(ctx: RouteContext) -> Response:
  """`{data: [{id, status, last_synced_at, consent_expires, aggregator, accounts_data}]}` for every bank connection of
  the company, in the table's order (the select had no order)."""
  try:
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text("SELECT id, status, last_synced_at, consent_expires, aggregator, accounts_data FROM bank_connections WHERE company_id = :c"),
            {"c": ctx.company_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": [pg_row(r) for r in rows]})


# ── The transactions page's own reads (banking.web.02) ──────────────────────────────────────────────────────────
#
# Each answers what the page's (or a dialog's) PostgREST query returned, scoped to the active company as RLS scoped
# it. A failure answers 500 with the error, as before, and the browser half (apps/web/src/lib/transactions/
# page-reads.ts) resolves `{ data, error }` so the page keeps its error branches.

# '*, transaction_voucher_links(journal_entry_id, role, journal_entry:journal_entries(voucher_series, voucher_number)),
#  parts_count:bank_transaction_parts(count)': parts_count is how many parts the row's Bankgirot split has, in
# PostgREST's `[{count}]` shape.
_TRANSACTION_LIST_SELECT = """
  t.*,
  COALESCE((
    SELECT json_agg(json_build_object(
      'journal_entry_id', l.journal_entry_id,
      'role', l.role,
      'journal_entry', (SELECT json_build_object('voucher_series', je.voucher_series, 'voucher_number', je.voucher_number)
                        FROM journal_entries je WHERE je.id = l.journal_entry_id AND je.company_id = t.company_id)
    ))
    FROM transaction_voucher_links l WHERE l.transaction_id = t.id AND l.company_id = t.company_id
  ), '[]'::json) AS transaction_voucher_links,
  (SELECT json_build_array(json_build_object('count', count(*)))
   FROM bank_transaction_parts p WHERE p.transaction_id = t.id AND p.company_id = t.company_id) AS parts_count
"""

# The window's rows can be booked: is_booked tells a stale pointer from a live one (withLivePointer on the page). The
# pending backlog never is, and it can be thousands. The EXISTS is Accounted's
# `is_booked(transactions)` computed column (20261101180100_one_open_bank_row.sql), inlined there too for speed.
_TRANSACTION_WINDOW_SELECT = f"""{_TRANSACTION_LIST_SELECT},
  EXISTS (SELECT 1 FROM bank_row_anchors a WHERE a.company_id = t.company_id AND a.transaction_id = t.id) AS is_booked
"""

_ROT_RUT_REQUEST_SELECT = """
  r.id, r.name, r.deduction_type, r.status, r.requested_total, r.decided_total, r.settlement_journal_entry_id,
  COALESCE((
    SELECT json_agg(json_build_object(
      'requested_amount', it.requested_amount,
      'invoice', (SELECT json_build_object('invoice_number', i.invoice_number) FROM invoices i WHERE i.id = it.invoice_id)
    ))
    FROM rot_rut_payout_request_items it WHERE it.request_id = r.id
  ), '[]'::json) AS items
"""


class PageReadFailed(Exception):
  def __init__(self, error: DBAPIError) -> None:
    super().__init__(get_error_message(error))


async def _rows(ctx: RouteContext, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  try:
    async with ctx.session.begin_nested():
      rows = (await ctx.session.execute(text(sql), params)).mappings().all()
  except DBAPIError as e:
    raise PageReadFailed(e) from e
  return [pg_row(r) for r in rows]


async def _soft(ctx: RouteContext, sql: str, params: dict[str, Any]) -> dict[str, Any]:
  """One of several reads the page ran side by side and judged one by one: `{data}` or `{data: null, error}`."""
  try:
    return {"data": await _rows(ctx, sql, params), "error": None}
  except PageReadFailed as e:
    return {"data": None, "error": {"message": str(e)}}


def _int(raw: str | None, default: int) -> int:
  try:
    return int(raw) if raw is not None else default
  except ValueError:
    return default


_OPEN_INVOICE_SQL = """i.document_type = 'invoice' AND i.credited_invoice_id IS NULL AND i.total >= 0
            AND i.status IN ('sent', 'overdue', 'partially_paid') AND i.remaining_amount > 0"""
"""filterOwedInvoices: real invoices (no proformas, no credit notes) that still owe something."""

_OPEN_SUPPLIER_INVOICE_SQL = "si.status = ANY(CAST(:statuses AS text[])) AND si.remaining_amount > 0"

_PASTE_OPEN_INVOICES_MAX = 20_000
"""PASTE_OPEN_INVOICES_MAX of open-invoice-search.ts: a bound on a runaway read."""


async def _ids(request: Request, *keys: str) -> dict[str, list[str]]:
  """Id lists from a JSON body (POST, so a long `.in()` list never meets a URL limit); anything not a uuid is dropped,
  as the page's UUID_RE guard dropped it before it reached a filter."""
  try:
    body = await request.json()
  except ValueError:
    body = {}
  out: dict[str, list[str]] = {}
  for key in keys:
    raw = body.get(key) if isinstance(body, dict) else None
    out[key] = [str(v) for v in raw if isinstance(v, str) and is_uuid(v)] if isinstance(raw, list) else []
  return out


def _period_sql(params: dict[str, Any], start: str | None, end: str | None) -> str:
  if not (start and end):
    return ""
  params.update(start=start, end=end)
  return " AND t.date >= CAST(CAST(:start AS text) AS date) AND t.date <= CAST(CAST(:end AS text) AS date)"


@router.get("/transactions/page-window", summary="A newest-first page of the transactions list", response_model=None)
@with_route_context("transaction.page_window")
async def transactions_page_window(request: Request, ctx: RouteContext) -> Response:
  """The page's window and load-more query: `.select(TRANSACTION_WINDOW_SELECT).eq('company_id')`, narrowed to
  `[start, end]` when the period filter is set, `.order('date', desc).order('id', asc).range(offset, offset+limit-1)`."""
  q = request.query_params
  start, end = q.get("start"), q.get("end")
  offset = max(_int(q.get("offset"), 0), 0)
  limit = max(_int(q.get("limit"), 50), 0)
  params: dict[str, Any] = {"c": ctx.company_id, "offset": offset, "limit": limit}
  where = "t.company_id = :c" + _period_sql(params, start, end)
  try:
    data = await _rows(
      ctx, f"SELECT {_TRANSACTION_WINDOW_SELECT} FROM transactions t WHERE {where} ORDER BY t.date DESC, t.id ASC OFFSET :offset LIMIT :limit", params
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/pending-rows", summary="Every pending row of the inbox", response_model=None)
@with_route_context("transaction.pending_rows")
async def transactions_pending_rows(ctx: RouteContext) -> Response:
  """The inbox backlog (fetchAllRows over `.is('is_business', null).eq('is_ignored', false)`, date desc, id asc):
  every row, one statement instead of PostgREST pages."""
  try:
    data = await _rows(
      ctx,
      f"""SELECT {_TRANSACTION_LIST_SELECT} FROM transactions t
          WHERE t.company_id = :c AND t.is_business IS NULL AND t.is_ignored = false ORDER BY t.date DESC, t.id ASC""",
      {"c": ctx.company_id},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/ignored-rows", summary="Every ignored row of a period", response_model=None)
@with_route_context("transaction.ignored_rows")
async def transactions_ignored_rows(request: Request, ctx: RouteContext) -> Response:
  """Alla → Ignorerade (fetchAllRows over `.select(TRANSACTION_WINDOW_SELECT).eq('is_ignored', true)`, narrowed to
  `[start, end]` when the period filter is set, date desc, id asc): every ignored row, not only those in the window."""
  params: dict[str, Any] = {"c": ctx.company_id}
  where = "t.company_id = :c AND t.is_ignored = true" + _period_sql(params, request.query_params.get("start"), request.query_params.get("end"))
  try:
    data = await _rows(ctx, f"SELECT {_TRANSACTION_WINDOW_SELECT} FROM transactions t WHERE {where} ORDER BY t.date DESC, t.id ASC", params)
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/row-count", summary="How many bank rows the company has", response_model=None)
@with_route_context("transaction.row_count")
async def transactions_row_count(ctx: RouteContext) -> Response:
  """`{count}` of `.select('id', {count: 'exact', head: true}).eq('company_id')`: a company with no row in any year
  meets the start card instead of the period line."""
  try:
    rows = await _rows(ctx, "SELECT count(*) AS n FROM transactions WHERE company_id = :c", {"c": ctx.company_id})
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"count": int(rows[0]["n"])})


@router.get("/transactions/giro-register", summary="The giro numbers the company has on file", response_model=None)
@with_route_context("transaction.giro_register")
async def transactions_giro_register(ctx: RouteContext) -> Response:
  """loadGiroRegister's three reads (src/lib/transactions/giro-register.ts) as buildGiroRegister's source: the
  company's own bankgiro and plusgiro (settings, then every cash account) and the supplier cards that carry a giro.
  A read that fails leaves its part empty: a missing reading is never an error."""
  return _json({"data": await load_giro_register_source(ctx.session, ctx.company_id)})


@router.post("/transactions/potential-matches", summary="The match hints a page of transactions points at", response_model=None)
@with_route_context("transaction.potential_matches")
async def transactions_potential_matches(request: Request, ctx: RouteContext) -> Response:
  """fetchPotentialMatches' four reads, each judged on its own as the page did: the hinted invoices still matchable
  (with customer), the hinted supplier invoices still matchable (with supplier), the hinted verifikat still posted,
  and the company's open ROT/RUT begäran (with items) when `rot_rut` is true."""
  ids = await _ids(request, "invoice_ids", "supplier_invoice_ids", "journal_entry_ids")
  try:
    body = await request.json()
  except ValueError:
    body = {}
  want_rot_rut = bool(body.get("rot_rut")) if isinstance(body, dict) else False
  empty: dict[str, Any] = {"data": [], "error": None}
  invoices = (
    await _soft(
      ctx,
      """SELECT i.*, (SELECT to_jsonb(cu) FROM customers cu WHERE cu.id = i.customer_id) AS customer
         FROM invoices i WHERE i.company_id = :c AND i.id = ANY(CAST(:ids AS uuid[]))
           AND i.status = ANY(CAST(:statuses AS text[])) AND i.remaining_amount > 0""",
      {"c": ctx.company_id, "ids": ids["invoice_ids"], "statuses": list(MATCHABLE_INVOICE_STATUSES)},
    )
    if ids["invoice_ids"]
    else empty
  )
  supplier_invoices = (
    await _soft(
      ctx,
      """SELECT si.*, (SELECT to_jsonb(s) FROM suppliers s WHERE s.id = si.supplier_id) AS supplier
         FROM supplier_invoices si WHERE si.company_id = :c AND si.id = ANY(CAST(:ids AS uuid[]))
           AND si.status = ANY(CAST(:statuses AS text[])) AND si.remaining_amount > 0""",
      {"c": ctx.company_id, "ids": ids["supplier_invoice_ids"], "statuses": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES)},
    )
    if ids["supplier_invoice_ids"]
    else empty
  )
  journal_entries = (
    await _soft(
      ctx,
      """SELECT id, voucher_series, voucher_number, entry_date, description FROM journal_entries
         WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND status = 'posted'""",
      {"c": ctx.company_id, "ids": ids["journal_entry_ids"]},
    )
    if ids["journal_entry_ids"]
    else empty
  )
  rot_rut = (
    await _soft(
      ctx,
      f"""SELECT {_ROT_RUT_REQUEST_SELECT} FROM rot_rut_payout_requests r
          WHERE r.company_id = :c AND r.status = ANY(CAST(:statuses AS text[])) AND r.settlement_journal_entry_id IS NULL
          ORDER BY r.created_at DESC""",
      {"c": ctx.company_id, "statuses": list(OPEN_ROT_RUT_PAYOUT_STATUSES)},
    )
    if want_rot_rut
    else {"data": None, "error": None}
  )
  return _json({"invoices": invoices, "supplier_invoices": supplier_invoices, "journal_entries": journal_entries, "rot_rut_payout_requests": rot_rut})


@router.post("/transactions/salary-run-payouts", summary="Which open bank rows pay out a booked salary run", response_model=None)
@with_route_context("transaction.salary_run_payouts")
async def transactions_salary_run_payouts(request: Request, ctx: RouteContext) -> Response:
  """Att bokföra's read of findSalaryRunPayouts for its open rows: `{data: {transaction_id: SalaryRunPayout}}`."""
  ids = (await _ids(request, "transaction_ids"))["transaction_ids"]
  try:
    rows = await _rows(
      ctx,
      """SELECT id, date, amount, currency, journal_entry_id, is_ignored, cash_account_id FROM transactions
         WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))""",
      {"c": ctx.company_id, "ids": ids},
    )
    async with ctx.session.begin_nested():
      found = await find_salary_run_payouts(ctx.session, ctx.company_id, rows)
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": found.links})


@router.get("/transactions/open-rot-rut-payout-requests", summary="The company's open ROT/RUT begäran", response_model=None)
@with_route_context("transaction.open_rot_rut_payout_requests")
async def open_rot_rut_payout_requests(ctx: RouteContext) -> Response:
  """InvoicePicker's manual fallback: the open, unsettled begäran with their items, newest first."""
  try:
    data = await _rows(
      ctx,
      f"""SELECT {_ROT_RUT_REQUEST_SELECT} FROM rot_rut_payout_requests r
          WHERE r.company_id = :c AND r.status = ANY(CAST(:statuses AS text[])) AND r.settlement_journal_entry_id IS NULL
          ORDER BY r.created_at DESC""",
      {"c": ctx.company_id, "statuses": list(OPEN_ROT_RUT_PAYOUT_STATUSES)},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/registered-expense-claims", summary="Every expense claim that waits for a payout", response_model=None)
@with_route_context("transaction.registered_expense_claims")
async def registered_expense_claims(ctx: RouteContext) -> Response:
  """fetchExpensePayoutMatches' claim pool (listExpenseClaimsAwaitingPayout): `expense_claims.select('id, employee_id, claimant_name, liability_account,
  amount_sek, expense_date').eq('status', 'registered')`, expense_date then id ascending, every row, less the claims
  on a payslip line of any run (salary repays those)."""
  try:
    data = await _rows(
      ctx,
      """SELECT id, employee_id, claimant_name, liability_account, amount_sek, expense_date FROM expense_claims ec
         WHERE company_id = :c AND status = 'registered'
           AND NOT EXISTS (SELECT 1 FROM salary_line_items li WHERE li.company_id = :c AND li.source_expense_claim_id = ec.id)
         ORDER BY expense_date ASC, id ASC""",
      {"c": ctx.company_id},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.post("/transactions/underlag-status-reads", summary="What the underlag badges of booked rows are computed from", response_model=None)
@with_route_context("transaction.underlag_status_reads")
async def underlag_status_reads(request: Request, ctx: RouteContext) -> Response:
  """The page's five reads per chunk of verifikat ids (posted entries' source types, current-version documents, the
  supplier invoices and payments whose retained document covers an entry, the no-document exemptions) plus the
  customer-invoice hänvisning (getInvoiceReferencesForJournalEntries). Any failure answers 500 and the page keeps
  the badges it has, as it did."""
  ids = (await _ids(request, "journal_entry_ids"))["journal_entry_ids"]
  params = {"c": ctx.company_id, "ids": ids}
  try:
    entries = await _rows(
      ctx, "SELECT id, source_type FROM journal_entries WHERE status = 'posted' AND id = ANY(CAST(:ids AS uuid[])) AND company_id = :c", params
    )
    documents = await _rows(
      ctx,
      "SELECT journal_entry_id FROM document_attachments WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND company_id = :c AND is_current_version = true",
      params,
    )
    supplier_invoices = await _rows(
      ctx,
      """SELECT si.registration_journal_entry_id, si.payment_journal_entry_id,
                (SELECT json_build_object('journal_entry_id', d.journal_entry_id) FROM document_attachments d WHERE d.id = si.document_id) AS document
         FROM supplier_invoices si
         WHERE si.company_id = :c AND si.document_id IS NOT NULL
           AND (si.registration_journal_entry_id = ANY(CAST(:ids AS uuid[])) OR si.payment_journal_entry_id = ANY(CAST(:ids AS uuid[])))""",
      params,
    )
    supplier_invoice_payments = await _rows(
      ctx,
      """SELECT p.journal_entry_id,
                (SELECT json_build_object(
                   'document_id', si.document_id,
                   'document', (SELECT json_build_object('journal_entry_id', d.journal_entry_id) FROM document_attachments d WHERE d.id = si.document_id))
                 FROM supplier_invoices si WHERE si.id = p.supplier_invoice_id) AS supplier_invoice
         FROM supplier_invoice_payments p WHERE p.company_id = :c AND p.journal_entry_id = ANY(CAST(:ids AS uuid[]))""",
      params,
    )
    exempt = await _rows(
      ctx, "SELECT journal_entry_id FROM journal_entry_no_doc_required WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND company_id = :c", params
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json(
    {
      "entries": entries,
      "documents": documents,
      "supplier_invoices": supplier_invoices,
      "supplier_invoice_payments": supplier_invoice_payments,
      "exempt": exempt,
    }
  )


@router.post("/transactions/invoice-references", summary="Issued invoices that back the given verifikat", response_model=None)
@with_route_context("transaction.invoice_references")
async def invoice_references(request: Request, ctx: RouteContext) -> Response:
  """getInvoiceReferencesForJournalEntries over the posted ids: `{data: {journal_entry_id: [invoice_id, ...]}}`."""
  ids = (await _ids(request, "journal_entry_ids"))["journal_entry_ids"]
  try:
    async with ctx.session.begin_nested():
      refs = await get_invoice_references_for_journal_entries(ctx.session, ctx.company_id, ids)
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": refs})


@router.get("/bank-connections/sync-list", summary="The bank connections the sync button acts on", response_model=None)
@with_route_context("bank_connection.sync_list")
async def bank_connection_sync_list(ctx: RouteContext) -> Response:
  """BankSyncNowButton's `bank_connections.select('id, bank_name, status, provider, last_synced_at, aggregator')
  .in('status', ['active', 'expired', 'error', 'pending_selection'])`."""
  try:
    data = await _rows(
      ctx,
      """SELECT id, bank_name, status, provider, last_synced_at, aggregator FROM bank_connections
         WHERE company_id = :c AND status IN ('active', 'expired', 'error', 'pending_selection')""",
      {"c": ctx.company_id},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/open-invoices", summary="Open customer invoices a payment can be matched to", response_model=None)
@with_route_context("transaction.open_invoices")
async def open_invoices(request: Request, ctx: RouteContext) -> Response:
  """searchOpenInvoices (`limit=200`), newest first: what
  filterOwedInvoices keeps (document_type 'invoice', not a credit note, a remaining balance), with the customer. `q`
  matches the invoice number or the customer's name across every open invoice, not only the newest."""
  term = js_trim(request.query_params.get("q") or "")
  limit = _int(request.query_params.get("limit"), 0)
  try:
    data = await _rows(
      ctx,
      f"""SELECT i.*, to_jsonb(cu) AS customer FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id
          WHERE i.company_id = :c AND {_OPEN_INVOICE_SQL}
            {"AND (i.invoice_number ILIKE :q OR cu.name ILIKE :q)" if term else ""}
          ORDER BY i.invoice_date DESC, i.id ASC{" LIMIT :limit" if limit > 0 else ""}""",
      {"c": ctx.company_id, "limit": limit, **({"q": f"%{escape_like_pattern(term)}%"} if term else {})},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.post("/transactions/paid-invoice-ids", summary="Which of the given invoices already carry a payment voucher", response_model=None)
@with_route_context("transaction.paid_invoice_ids")
async def paid_invoice_ids(request: Request, ctx: RouteContext) -> Response:
  """loadOpenInvoicesForMatch's status-leak guard: `invoice_payments.select('invoice_id').in('invoice_id', ids)
  .not('journal_entry_id', 'is', null)`."""
  ids = (await _ids(request, "ids"))["ids"]
  try:
    data = await _rows(
      ctx,
      "SELECT invoice_id FROM invoice_payments WHERE company_id = :c AND invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL",
      {"c": ctx.company_id, "ids": ids},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/open-supplier-invoices", summary="Open supplier invoices a payment can be matched to", response_model=None)
@with_route_context("transaction.open_supplier_invoices")
async def open_supplier_invoices(request: Request, ctx: RouteContext) -> Response:
  """searchOpenSupplierInvoices (`limit=200`), newest first: the
  statuses match-supplier-invoice takes a payment in (registered too), with a remaining balance and the supplier. `q`
  matches the supplier's invoice number or name across every open invoice."""
  q = request.query_params
  term = js_trim(q.get("q") or "")
  limit = _int(q.get("limit"), 0)
  try:
    data = await _rows(
      ctx,
      f"""SELECT si.*, to_jsonb(s) AS supplier FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
          WHERE si.company_id = :c AND {_OPEN_SUPPLIER_INVOICE_SQL}
            {"AND (si.supplier_invoice_number ILIKE :q OR s.name ILIKE :q)" if term else ""}
          ORDER BY si.invoice_date DESC, si.id ASC{" LIMIT :limit" if limit > 0 else ""}""",
      {
        "c": ctx.company_id,
        "statuses": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES),
        "limit": limit,
        **({"q": f"%{escape_like_pattern(term)}%"} if term else {}),
      },
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.post("/transactions/paid-supplier-invoice-ids", summary="Which of the given supplier invoices already carry a payment voucher", response_model=None)
@with_route_context("transaction.paid_supplier_invoice_ids")
async def paid_supplier_invoice_ids(request: Request, ctx: RouteContext) -> Response:
  """loadOpenInvoicesForMatch's status-leak guard over supplier_invoice_payments."""
  ids = (await _ids(request, "ids"))["ids"]
  try:
    data = await _rows(
      ctx,
      """SELECT supplier_invoice_id FROM supplier_invoice_payments
         WHERE company_id = :c AND supplier_invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL""",
      {"c": ctx.company_id, "ids": ids},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.post("/transactions/invoices-for-paste", summary="The invoices a pasted list of numbers is resolved against", response_model=None)
@with_route_context("transaction.invoices_for_paste")
async def invoices_for_paste(request: Request, ctx: RouteContext) -> Response:
  """loadInvoicesForPaste's reads: every open invoice of the direction (`open`, by id) and the invoices outside that set
  (`closed`) whose number, or for a supplier invoice also payment reference, is one of `numbers`."""
  try:
    body = await request.json()
  except ValueError:
    body = {}
  body = body if isinstance(body, dict) else {}
  raw = body.get("numbers")
  numbers = [n for n in raw if isinstance(n, str) and "\x00" not in n] if isinstance(raw, list) else []
  params: dict[str, Any] = {"c": ctx.company_id}
  if body.get("kind") == "supplier":
    params["statuses"] = list(MATCHABLE_SUPPLIER_INVOICE_STATUSES)
    select = """SELECT si.id, si.supplier_invoice_number, si.payment_reference, si.arrival_number, si.status, si.total,
                       si.remaining_amount, si.currency, si.exchange_rate, si.due_date, si.invoice_date,
                       CASE WHEN s.id IS NOT NULL THEN jsonb_build_object('name', s.name) END AS supplier
                FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
                WHERE si.company_id = :c"""
    is_open, row_id = _OPEN_SUPPLIER_INVOICE_SQL, "si.id"
    named = "(si.supplier_invoice_number = ANY(CAST(:numbers AS text[])) OR si.payment_reference = ANY(CAST(:numbers AS text[])))"
  else:
    select = """SELECT i.id, i.invoice_number, i.status, i.total, i.remaining_amount, i.currency, i.exchange_rate, i.due_date,
                       i.invoice_date, CASE WHEN cu.id IS NOT NULL THEN jsonb_build_object('name', cu.name) END AS customer
                FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id
                WHERE i.company_id = :c"""
    is_open, row_id = _OPEN_INVOICE_SQL, "i.id"
    named = "i.invoice_number = ANY(CAST(:numbers AS text[]))"
  try:
    open_rows = await _rows(ctx, f"{select} AND {is_open} ORDER BY {row_id} LIMIT {_PASTE_OPEN_INVOICES_MAX}", params)
    named_rows = await _rows(ctx, f"{select} AND {named} ORDER BY {row_id}", {"c": ctx.company_id, "numbers": numbers}) if numbers else []
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  open_ids = {row["id"] for row in open_rows}
  return _json({"data": {"open": open_rows, "closed": [row for row in named_rows if row["id"] not in open_ids]}})


@router.post("/transactions/invoices-by-id", summary="Invoices of one direction by id, with the counterparty", response_model=None)
@with_route_context("transaction.invoices_by_id")
async def invoices_by_id(request: Request, ctx: RouteContext) -> Response:
  """MatchAllocationDialog's prefill read: the suggested invoices past the newest the picker loads."""
  try:
    body = await request.json()
  except ValueError:
    body = {}
  ids = (await _ids(request, "ids"))["ids"]
  supplier = isinstance(body, dict) and body.get("kind") == "supplier"
  sql = (
    """SELECT si.*, to_jsonb(s) AS supplier FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
       WHERE si.company_id = :c AND si.id = ANY(CAST(:ids AS uuid[]))"""
    if supplier
    else """SELECT i.*, to_jsonb(cu) AS customer FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id
       WHERE i.company_id = :c AND i.id = ANY(CAST(:ids AS uuid[]))"""
  )
  try:
    data = await _rows(ctx, sql, {"c": ctx.company_id, "ids": ids})
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})


@router.get("/transactions/unmatched-outgoing", summary="Unmatched outgoing bank transactions an invoice can be paid against", response_model=None)
@with_route_context("transaction.unmatched_outgoing")
async def unmatched_outgoing(request: Request, ctx: RouteContext) -> Response:
  """BankTransactionPicker's read (searchUnmatchedOutgoingTransactions): the open bank rows (open_bank_rows) with money
  out and no invoice or supplier invoice link, newest first, at most 200. `q` matches the description across every
  such row, not only the newest. No currency filter: the picker ranks by currency and amount itself."""
  term = js_trim(request.query_params.get("q") or "")
  try:
    data = await _rows(
      ctx,
      f"""SELECT id, date, description, amount, currency FROM open_bank_rows
         WHERE company_id = :c AND amount < 0 AND supplier_invoice_id IS NULL AND invoice_id IS NULL
         {"AND description ILIKE :q" if term else ""}
         ORDER BY date DESC, id LIMIT 200""",
      {"c": ctx.company_id, **({"q": f"%{escape_like_pattern(term)}%"} if term else {})},
    )
  except PageReadFailed as e:
    return _json({"error": str(e)}, 500)
  return _json({"data": data})
