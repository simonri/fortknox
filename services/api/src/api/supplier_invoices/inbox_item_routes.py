"""The invoice-inbox item routes (src/extensions/general/invoice-inbox/index.ts, purchasing.api.02): list and read
items, the processing timeline, the credit target, field edits and a wholesale BYO reading, supplier and transaction
matches, delete, convert to a supplier invoice, direct booking, bulk booking, the booking suggestion, the purchases
still missing their underlag and the received-mail history.

Each supabase call of the TS was its own statement: here each read runs in a savepoint (api.documents.repository.fetch)
and hands back the error the way supabase-js did, so the route goes on as the TS did.
"""

import math
import time
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from api.arkiv import service as arkiv
from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping import engine
from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.mapping_engine import evaluate_mapping_rules
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE, pg_row
from api.bookkeeping.service import bookkeeping_error_response, link_basis_columns
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.common.api_schemas.banking import BookInboxItemDirectlySchema, BulkBookInboxSchema
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.js_error import error_message
from api.common.js_json import js_stringify, js_to_number, to_js_value
from api.common.logger import create_logger
from api.common.zod import ZodValidationError, js_trim, parse, zod_output
from api.companies.entity_type import resolve_company_entity_type
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.documents import repository
from api.documents.channel_context_notes import render_channel_context_notes
from api.documents.inbox_convert import convert_inbox_item_to_supplier_invoice
from api.documents.inbox_item_actions import UpdateInboxItemFieldsSchema, delete_inbox_item, unmatch_inbox_item_transaction, update_inbox_item_fields
from api.documents.inbox_kind import resolve_inbox_kind
from api.documents.inbox_match import match_inbox_item_supplier, match_inbox_item_transaction
from api.expenses.receipt_hunt.portal_directory import lookup_portal
from api.integrations.types import ExtensionContext
from api.money import round_ore, to_double
from api.supplier_invoices import credit_target
from api.supplier_invoices.extract_invoice_fields import parse_extraction_schema
from api.supplier_invoices.fallback_kontering import build_fallback_kontering_lines
from api.supplier_invoices.inbox_common import (
  BodyError,
  check_inbox_quota,
  extension_log,
  failure_response,
  operation_context,
  path_id,
  read_json,
  respond,
  unauthorized,
  zod_error_message,
)
from api.suppliers.match import match_supplier_id
from api.transactions import categorize_core, inbox_underlag
from api.transactions.purchases_without_underlag import fetch_purchases_without_underlag

# Received-mail panel window (#2181): 30 days covers "the mail I sent last week"; the hard cap keeps the query bounded.
INBOUND_HISTORY_DEFAULT_DAYS = 30
INBOUND_HISTORY_MAX_DAYS = 365
INBOUND_HISTORY_LIMIT = 200

_LIST_COLUMNS = ", ".join(
  [
    "id", "status", "source", "created_at", "extracted_data",
    "matched_supplier_id", "document_id", "email_from", "email_subject",
    "email_received_at", "email_body_text", "error_message",
    "created_supplier_invoice_id",
    "matched_transaction_id", "created_journal_entry_id",
    "resend_email_id", "extraction_skipped", "channel_context", "kind_hint",
    "routed_to_arkiv_at", "routed_doc_type",
  ]
)  # fmt: skip


def _message(error: dict[str, Any]) -> Any:
  return error.get("message")


def _s(value: Any) -> str | None:
  return None if value is None else str(value)


async def _parsed(request: Request, schema: Any) -> Any:
  """`Schema.parse(await request.json())`, raising BodyError with the thrown error's message."""
  raw = await read_json(request)
  try:
    return parse(schema, raw)
  except ZodValidationError as e:
    raise BodyError(zod_error_message(e)) from e


def _unstamped(row: dict[str, Any]) -> bool:
  return not row.get("created_journal_entry_id") and not row.get("created_supplier_invoice_id")


# ── GET /items ────────────────────────────────────────────────────────────────────────────────────────────────────


async def list_items(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()

  status = request.query_params.get("status")
  # The inbox is a workqueue and booked items drop out of the default view client-side, so a low cap silently hid
  # active underlag behind older booked ones. 500 covers realistic single-company volumes.
  raw_limit = request.query_params.get("limit")
  wanted = js_to_number(raw_limit) if raw_limit is not None else 0.0
  limit = min(max(1, wanted if wanted == wanted and wanted != 0 else 50), 500)

  params: dict[str, Any] = {"c": ctx.company_id, "n": int(limit)}
  where = "company_id = CAST(:c AS uuid)"
  if status:
    where += " AND status = :status"
    params["status"] = status
  fetched = await repository.fetch(ctx.session, f"SELECT {_LIST_COLUMNS} FROM invoice_inbox_items WHERE {where} ORDER BY created_at DESC LIMIT :n", params)
  if fetched.error is not None:
    return respond({"error": _message(fetched.error)}, 500)

  # Enrich matched-but-unstamped items with the verifikat that anchors their transaction, when it is already booked:
  # the stamp is UNIQUE per verifikat, so on a samlingsverifikat only one of N items can carry it.
  rows = [pg_row(r) for r in fetched.rows]
  unresolved = [r for r in rows if r.get("matched_transaction_id") and _unstamped(r)]
  unresolved_tx_ids = list(dict.fromkeys(r["matched_transaction_id"] for r in unresolved))
  booked_by_tx = await inbox_underlag.resolve_booked_journal_entry_ids(ctx.session, ctx.company_id, unresolved_tx_ids)
  # Per-item honesty (#1548): the transaction being booked says a verifikat exists, not that THIS item's underlag
  # reached it.
  anchoring = await inbox_underlag.resolve_underlag_anchoring(
    ctx.session,
    ctx.company_id,
    [
      {"id": r["id"], "document_id": r.get("document_id"), "journalEntryId": booked_by_tx[r["matched_transaction_id"]]}
      for r in unresolved
      if r["matched_transaction_id"] in booked_by_tx
    ],
  )
  items: list[dict[str, Any]] = []
  for r in rows:
    derived_entry_id = booked_by_tx.get(r["matched_transaction_id"]) if r.get("matched_transaction_id") else None
    # Absent from the anchoring map means the document row could not be read: 'unknown', never booked on a guess.
    verdict = anchoring.get(r["id"])
    underlag_status = (verdict["status"] if verdict is not None else "unknown") if derived_entry_id and _unstamped(r) else None
    items.append({**r, "matched_transaction_journal_entry_id": derived_entry_id, "underlag_status": underlag_status})

  # A receipt routed here before its reading landed: the document's own reading stands in for the item's.
  unread = [i["document_id"] for i in items if i.get("extracted_data") is None and i.get("document_id")]
  if unread:
    docs = await repository.fetch(
      ctx.session,
      "SELECT id, extracted_data FROM document_attachments WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
      {"ids": unread, "c": ctx.company_id},
    )
    if docs.error is not None:
      return respond({"error": _message(docs.error)}, 500)
    reading_of = {str(d["id"]): d["extracted_data"] for d in docs.rows if d.get("extracted_data")}
    for item in items:
      if item.get("extracted_data") is None and item.get("document_id") and item["document_id"] in reading_of:
        item["extracted_data"] = reading_of.get(item["document_id"])
        item["extraction_skipped"] = False

  # arkiv_section: whether the Dokument section is open for this company, so the "routed to the archive" line links
  # there only when the link leads somewhere.
  return respond({"data": {"items": items, "count": len(items), "arkiv_section": arkiv.is_arkiv_section_enabled(ctx.company_id)}})


# ── GET /items/:id/history ────────────────────────────────────────────────────────────────────────────────────────


async def item_history(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  item = (
    await repository.fetch(
      ctx.session,
      "SELECT id, correlation_id, company_id FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": item_id, "c": ctx.company_id},
    )
  ).first
  if item is None:
    return respond({"error": "Not found"}, 404)
  if not item.get("correlation_id"):
    return respond({"data": {"events": []}})

  events = await repository.fetch(
    ctx.session,
    """
      SELECT event_id, event_type, occurred_at, payload, actor, causation_id FROM processing_history
       WHERE company_id = CAST(:c AS uuid) AND correlation_id = :corr ORDER BY occurred_at ASC LIMIT 100
    """,
    {"c": ctx.company_id, "corr": item["correlation_id"]},
  )
  if events.error is not None:
    return respond({"error": _message(events.error)}, 500)
  return respond({"data": {"events": [pg_row(e) for e in events.rows]}})


# ── GET /items/:id/credit-target ──────────────────────────────────────────────────────────────────────────────────


async def item_credit_target(request: Request, ctx: ExtensionContext | None) -> Response:
  """Which invoice a credit note in the inbox credits (issue #2980): the rail asks here before Kreditera."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  fetched = await repository.fetch(
    ctx.session,
    "SELECT id, kind_hint, matched_supplier_id, extracted_data, document_id FROM invoice_inbox_items "
    + "WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": item_id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    return failure_response({"ok": False, "code": "UNKNOWN_ERROR", "error": fetched.error}, ctx.request_id)
  if fetched.first is None:
    return failure_response({"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}, ctx.request_id)

  row = pg_row(fetched.first)
  # Same stand-in as the item routes: the document's reading when the item has none.
  if row.get("extracted_data") is None and row.get("document_id"):
    doc = (
      await repository.fetch(
        ctx.session,
        "SELECT extracted_data FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": row["document_id"], "c": ctx.company_id},
      )
    ).first
    row["extracted_data"] = doc.get("extracted_data") if doc is not None else None
  if resolve_inbox_kind(row) != "credit_note":
    return respond({"data": {"is_credit_note": False, "credit_target": None}})
  target = await credit_target.resolve_inbox_credit_target(ctx.session, ctx.company_id, row)
  return respond({"data": {"is_credit_note": True, "credit_target": target}})


# ── GET /items/:id ────────────────────────────────────────────────────────────────────────────────────────────────


async def get_item(request: Request, ctx: ExtensionContext | None) -> Response:
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  fetched = await repository.fetch(
    ctx.session,
    "SELECT * FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": item_id, "c": ctx.company_id},
  )
  # `.single()`: no row is PostgREST's PGRST116 error, which this route answers as a 500 like any other.
  if fetched.error is not None:
    return respond({"error": _message(fetched.error)}, 500)
  if len(fetched.rows) != 1:
    return respond({"error": SINGLE_ROW_MESSAGE}, 500)

  # Same enrichment as the list: the detail rail must not offer to book a matched transaction that is booked.
  row = pg_row(fetched.rows[0])
  matched_entry_id: str | None = None
  underlag_status: str | None = None
  if row.get("matched_transaction_id") and _unstamped(row):
    booked_by_tx = await inbox_underlag.resolve_booked_journal_entry_ids(ctx.session, ctx.company_id, [row["matched_transaction_id"]])
    matched_entry_id = booked_by_tx.get(row["matched_transaction_id"])
    if matched_entry_id:
      anchoring = await inbox_underlag.resolve_underlag_anchoring(
        ctx.session, ctx.company_id, [{"id": row["id"], "document_id": row.get("document_id"), "journalEntryId": matched_entry_id}]
      )
      verdict = anchoring.get(row["id"])
      underlag_status = verdict["status"] if verdict is not None else "unknown"

  if row.get("extracted_data") is None and row.get("document_id"):
    doc = (
      await repository.fetch(
        ctx.session,
        "SELECT id, extracted_data FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": row["document_id"], "c": ctx.company_id},
      )
    ).first
    reading = doc.get("extracted_data") if doc is not None else None
    if reading:
      row["extracted_data"] = reading
      row["extraction_skipped"] = False

  return respond({"data": {**row, "matched_transaction_journal_entry_id": matched_entry_id, "underlag_status": underlag_status}})


# ── PATCH /items/:id/fields ───────────────────────────────────────────────────────────────────────────────────────


async def update_item_fields(request: Request, ctx: ExtensionContext | None) -> Response:
  """Manual edits of the reading (merge, supplier-invoice lock, optimistic concurrency in
  api.documents.inbox_item_actions, shared with the v1 operation inbox-items.update-extracted-data)."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  try:
    body = zod_output(await _parsed(request, UpdateInboxItemFieldsSchema))
  except BodyError as e:
    return respond({"error": e.message}, 400)

  outcome = await update_inbox_item_fields(operation_context(ctx), item_id, body)
  if not outcome["ok"]:
    return failure_response(outcome, ctx.request_id)
  if outcome.get("dryRun"):
    return respond({"data": outcome["preview"]})
  return respond({"data": outcome["data"]})


# ── PUT /items/:id/extracted-data ─────────────────────────────────────────────────────────────────────────────────


async def replace_extracted_data(request: Request, ctx: ExtensionContext | None) -> Response:
  """Replace the reading wholesale (BYO extraction): validated by the schema that gates the AI output, so downstream
  consumers cannot tell agent-supplied from AI-extracted data."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  # Rate-limited like fresh uploads: both paths inject extracted_data (ISO 27001 A.8.12, data-injection guard).
  rl = await check_inbox_quota(ctx.session, ctx.company_id)
  if not rl.ok:
    return respond(
      {"error": "För många förfrågningar, försök igen om en stund."},
      429,
      {"Retry-After": str(rl.retry_after_sec)} if rl.retry_after_sec else None,
    )

  try:
    # BYO data gets 0.95 so the UI can tell it from a perfect AI parse (financial-data provenance, A.8.12).
    extracted = {**parse_extraction_schema(await read_json(request)), "confidence": 0.95}
  except BodyError as e:
    return respond({"error": e.message}, 400)
  except ZodValidationError as e:
    return respond({"error": zod_error_message(e)}, 400)

  item = (
    await repository.fetch(
      ctx.session,
      "SELECT id, company_id, created_supplier_invoice_id FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": item_id, "c": ctx.company_id},
    )
  ).first
  if item is None:
    return respond({"error": "Not found"}, 404)
  # Explicit tenant boundary assertion alongside the filter (V4.5.1 defense-in-depth).
  if str(item["company_id"]) != ctx.company_id:
    return respond({"error": "Not found"}, 404)
  if item.get("created_supplier_invoice_id"):
    return respond({"error": "Posten är redan kopplad till en leverantörsfaktura och kan inte ändras."}, 409)

  # The agent's fields trigger the same supplier auto-link the AI path uses.
  matched_supplier_id = await match_supplier_id(ctx.session, ctx.company_id, extracted["supplier"])

  updated = await repository.fetch(
    ctx.session,
    """
      UPDATE invoice_inbox_items SET extracted_data = CAST(:data AS jsonb), matched_supplier_id = CAST(:s AS uuid)
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      RETURNING id, extracted_data, matched_supplier_id
    """,
    {"data": _jsonb(extracted), "s": matched_supplier_id, "id": item_id, "c": ctx.company_id},
  )
  if updated.error is not None:
    return respond({"error": _message(updated.error)}, 500)
  if len(updated.rows) != 1:
    return respond({"error": SINGLE_ROW_MESSAGE}, 500)

  # Audit the BYO override (GDPR Art. 5(1)(f), SOC 2 CC9.2); a failure is logged and never blocks the response.
  try:
    await append_processing_history_with_session(
      ctx.session,
      AppendEventInput(
        company_id=ctx.company_id,
        correlation_id=item_id,
        aggregate_type="Document",
        aggregate_id=item_id,
        event_type="DocumentExtractionOverridden",
        payload={
          "inbox_item_id": item_id,
          "channel": "rest_api",
          "has_supplier_org_number": extracted["supplier"].get("orgNumber") is not None,
          "has_invoice_number": extracted["invoice"].get("invoiceNumber") is not None,
          "extracted_total": extracted["totals"].get("total"),
          "matched_supplier_id": matched_supplier_id,
        },
        actor={"type": "user", "id": ctx.user_id},
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as audit_err:
    extension_log.error("[invoice-inbox] Failed to append DocumentExtractionOverridden:", {"error": error_message(audit_err)})

  return respond({"data": pg_row(updated.rows[0])})


def _jsonb(value: Any) -> str:
  return js_stringify(to_js_value(value))


# ── POST /items/:id/match-supplier, /match-transaction, /unmatch-transaction ──────────────────────────────────────


async def _json_object(request: Request) -> Any:
  """`await request.json()` read as an object: property access on null throws, as `body.x` did."""
  body = await read_json(request)
  if body is None:
    raise TypeError("Cannot read properties of null")
  return body if isinstance(body, dict) else {}


async def match_supplier(request: Request, ctx: ExtensionContext | None) -> Response:
  """Rules in api.documents.inbox_match (v1: inbox-items.match-supplier)."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)
  try:
    body = await _json_object(request)
  except BodyError:
    return respond({"error": "Invalid JSON"}, 400)
  supplier_id = body.get("supplier_id")
  if not supplier_id or not isinstance(supplier_id, str):
    return respond({"error": "supplier_id required"}, 400)

  outcome = await match_inbox_item_supplier(operation_context(ctx), item_id, supplier_id)
  if not outcome["ok"]:
    return failure_response(outcome, ctx.request_id)
  if outcome.get("dryRun"):
    return respond({"data": outcome["preview"]})
  return respond({"data": outcome["data"]})


async def match_transaction(request: Request, ctx: ExtensionContext | None) -> Response:
  """Sets invoice_inbox_items.matched_transaction_id (the TransactionMatchPicker dialog). Rules in
  api.documents.inbox_match (v1: inbox-items.match-transaction)."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)
  try:
    body = await _json_object(request)
  except BodyError:
    return respond({"error": "Invalid JSON"}, 400)
  transaction_id = body.get("transaction_id")
  if not transaction_id or not isinstance(transaction_id, str):
    return respond({"error": "transaction_id required"}, 400)

  outcome = await match_inbox_item_transaction(operation_context(ctx), item_id, transaction_id)
  if not outcome["ok"]:
    return failure_response(outcome, ctx.request_id)
  if outcome.get("dryRun"):
    return respond({"data": outcome["preview"]})
  return respond({"data": outcome["data"]})


_CANDIDATE_COLUMNS = "id, date, description, merchant_name, amount, currency, amount_sek, exchange_rate"


async def transaction_candidates(request: Request, ctx: ExtensionContext | None) -> Response:
  """The TransactionMatchPicker dialog's transactions select (purchasing.web.03), which Accounted ran through
  supabase-js: the company's uncategorised rows (journal_entry_id IS NULL), newest first, 300 of them; with `search`
  (the picker sends it from 2 characters, PostgREST's filter characters already stripped) those whose description or
  merchant_name contains it (ILIKE, as `.or('description.ilike.%s%,merchant_name.ilike.%s%')`, where PostgREST reads
  `*` as `%`), 100 of them."""
  if ctx is None:
    return unauthorized()
  search = request.query_params.get("search") or ""
  params: dict[str, Any] = {"c": ctx.company_id}
  where = "company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL"
  if search:
    where += " AND (description ILIKE :pattern OR merchant_name ILIKE :pattern)"
    params["pattern"] = f"%{search.replace('*', '%')}%"
  limit = 100 if search else 300
  fetched = await repository.fetch(ctx.session, f"SELECT {_CANDIDATE_COLUMNS} FROM transactions WHERE {where} ORDER BY date DESC LIMIT {limit}", params)
  if fetched.error is not None:
    return respond({"error": _message(fetched.error)}, 500)
  return respond({"data": [pg_row(r) for r in fetched.rows]})


async def unmatch_transaction(request: Request, ctx: ExtensionContext | None) -> Response:
  """Clear matched_transaction_id (user mistake / re-match). Rules in api.documents.inbox_item_actions."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  outcome = await unmatch_inbox_item_transaction(operation_context(ctx), item_id)
  if not outcome["ok"]:
    return failure_response(outcome, ctx.request_id)
  if outcome.get("dryRun"):
    return respond({"data": outcome["preview"]})
  return respond({"data": {"id": outcome["data"]["id"], "matched_transaction_id": None}})


# ── GET /inbound-history ──────────────────────────────────────────────────────────────────────────────────────────


def _js_integer(value: float) -> bool:
  return math.isfinite(value) and value == int(value)


async def inbound_history(request: Request, ctx: ExtensionContext | None) -> Response:
  """One row per mail and inbox from the InboundMailReceived events the webhook appends (#2181), so a user can tell
  "never arrived" from "arrived and was rejected". Sender and subject are not in the payload; the filed item ids are."""
  if ctx is None:
    return unauthorized()

  raw_days = request.query_params.get("days")
  days = float(INBOUND_HISTORY_DEFAULT_DAYS) if raw_days is None else js_to_number(raw_days)
  if not _js_integer(days) or days < 1 or days > INBOUND_HISTORY_MAX_DAYS:
    return respond({"error": f"days must be an integer between 1 and {INBOUND_HISTORY_MAX_DAYS}"}, 400)
  since = datetime.fromtimestamp(time.time() - days * 24 * 60 * 60, UTC)

  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT event_id, correlation_id, occurred_at, payload FROM processing_history
       WHERE company_id = CAST(:c AS uuid) AND event_type = 'InboundMailReceived' AND occurred_at >= :since
       ORDER BY occurred_at DESC LIMIT :n
    """,
    # One past the cap: the extra row only says whether older mail in the window was cut off.
    {"c": ctx.company_id, "since": since, "n": INBOUND_HISTORY_LIMIT + 1},
  )
  if fetched.error is not None:
    return respond({"error": _message(fetched.error)}, 500)
  has_more = len(fetched.rows) > INBOUND_HISTORY_LIMIT
  page = fetched.rows[:INBOUND_HISTORY_LIMIT]

  # The event stores inbox_id only (no address); the company's own addresses are resolved here, for its own members.
  inboxes: dict[str, dict[str, Any]] = {}
  if page:
    rows = await repository.fetch(ctx.session, "SELECT id, local_part, status FROM company_inboxes WHERE company_id = CAST(:c AS uuid)", {"c": ctx.company_id})
    for row in rows.rows:
      inboxes[str(row["id"])] = {"local_part": row["local_part"], "status": row["status"]}

  mails: list[dict[str, Any]] = []
  for row in page:
    payload = row["payload"] if isinstance(row["payload"], dict) else {}
    inbox_id = payload.get("inbox_id")
    inbox = inboxes.get(inbox_id) if isinstance(inbox_id, str) else None
    mails.append(
      {
        "event_id": row["event_id"],
        "email_id": row["correlation_id"],
        "occurred_at": row["occurred_at"],
        **payload,
        "inbox_local_part": inbox["local_part"] if inbox else None,
        "inbox_status": inbox["status"] if inbox else None,
      }
    )
  return respond({"data": {"days": int(days), "has_more": has_more, "mails": mails}})


# ── DELETE /items/:id ─────────────────────────────────────────────────────────────────────────────────────────────


async def delete_item(request: Request, ctx: ExtensionContext | None) -> Response:
  """Rules in api.documents.inbox_item_actions (v1: inbox-items.delete)."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  outcome = await delete_inbox_item(operation_context(ctx), item_id)
  if not outcome["ok"]:
    return failure_response(outcome, ctx.request_id)
  if outcome.get("dryRun"):
    return respond({"data": outcome["preview"]})
  return respond({"data": {"id": item_id, "deleted": True}})


# ── POST /items/:id/convert ───────────────────────────────────────────────────────────────────────────────────────


async def convert_item(request: Request, ctx: ExtensionContext | None) -> Response:
  """Convert to a supplier invoice. Rules in api.documents.inbox_convert, shared with the v1 operation
  inbox-items.convert-to-supplier-invoice."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  try:
    body = await _parsed(request, CreateSupplierInvoiceSchema)
  except BodyError as e:
    return respond({"error": e.message}, 400)

  outcome = await convert_inbox_item_to_supplier_invoice(operation_context(ctx), item_id, body, emit=ctx.emit)
  if not outcome.ok:
    return failure_response(outcome, ctx.request_id)
  if outcome.dry_run:
    return respond({"data": outcome.preview})
  data = outcome.data or {}
  return respond(
    {
      "data": {
        **data["invoice"],
        "items": data["items"],
        "registration_journal_entry_id": data.get("registration_journal_entry_id"),
        "inbox_item_id": data.get("inbox_item_id"),
      }
    }
  )


# ── POST /items/:id/book-direct ───────────────────────────────────────────────────────────────────────────────────


async def book_direct(request: Request, ctx: ExtensionContext | None) -> Response:
  """Book the item directly as a manual verifikat (kontantmetoden, ad-hoc receipts): optionally against a bank
  transaction, else a standalone verifikat. The source document is attached to the entry (BFL 5 kap 6 §)."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  try:
    body: dict[str, Any] = zod_output(await _parsed(request, BookInboxItemDirectlySchema))
  except BodyError as e:
    return respond({"error": e.message}, 400)

  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, document_id, status, created_supplier_invoice_id, created_journal_entry_id, matched_transaction_id, correlation_id, channel_context
        FROM invoice_inbox_items WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """,
    {"id": item_id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    # The real DB error, not a masked 404 (a lagging migration on a local DB was the common cause).
    extension_log.error("[invoice-inbox/book-direct] Item lookup failed:", fetched.error)
    return respond({"error": f"Kunde inte slå upp posten: {_message(fetched.error)}"}, 500)
  if fetched.first is None:
    return respond({"error": "Inbox item not found"}, 404)
  item = pg_row(fetched.first)
  if item.get("created_supplier_invoice_id"):
    return respond({"error": "Posten är redan kopplad till en leverantörsfaktura."}, 409)
  if item.get("created_journal_entry_id"):
    return respond({"error": "Posten är redan bokförd."}, 409)

  transaction: dict[str, Any] | None = None
  body_transaction_id = _s(body.get("transaction_id"))
  source_transaction_id = body_transaction_id if body_transaction_id is not None else item.get("matched_transaction_id")
  if source_transaction_id:
    tx = await repository.fetch(
      ctx.session,
      "SELECT id, journal_entry_id, cash_account_id, date, amount, currency FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": source_transaction_id, "c": ctx.company_id},
    )
    if tx.error is not None or tx.first is None:
      return respond({"error": "Transaktion hittades inte"}, 404)
    if tx.first.get("journal_entry_id"):
      return respond({"error": "Transaktionen är redan bokförd"}, 409)
    transaction = pg_row(tx.first)

  # A WhatsApp item with NO notes field at all defaults to the rendered chat context; `notes: ""` is the user
  # clearing it and stays cleared (presence decides, not truthiness). The caption is excluded.
  if "notes" not in body:
    effective_notes = render_channel_context_notes(item.get("channel_context"))
  else:
    effective_notes = js_trim(body["notes"]) or None

  entry_input: dict[str, Any] = {
    "fiscal_period_id": body["fiscal_period_id"],
    "entry_date": body["entry_date"],
    "description": body["description"],
    "source_type": "bank_transaction" if body_transaction_id else "inbox_item",
    "source_id": transaction["id"] if body_transaction_id and transaction is not None else item["id"],
  }
  try:
    if transaction is not None:
      settlement = await resolve_settlement_account(
        ctx.session, ctx.company_id, transaction.get("cash_account_id"), create_logger("invoice-inbox.book-direct"), transaction.get("currency")
      )
      entry_input["bank_booking_context"] = [bank_booking_context(transaction, settlement)]
    if effective_notes is not None:
      entry_input["notes"] = effective_notes
    entry_input["lines"] = body["lines"]
    journal_entry = await engine.create_journal_entry(ctx.session, ctx.company_id, ctx.user_id, entry_input)
  except Exception as err:
    typed = bookkeeping_error_response(err)
    if typed is not None:
      return typed
    return respond({"error": error_message(err) or "Kunde inte skapa verifikation"}, 400)

  # Link the source document to the new entry. Best-effort: the entry itself is already posted.
  if item.get("document_id"):
    try:
      # The verifikat was booked from this document.
      await link_to_journal_entry(ctx.session, ctx.company_id, item["document_id"], str(journal_entry["id"]), link_basis_columns("user_created"))
    except Exception as err:
      extension_log.error("[invoice-inbox/book-direct] Document link failed:", {"error": error_message(err)})

  # The transaction this verifikat settles: the one the caller named, or the one the item was already matched to.
  booked_transaction_id = (transaction["id"] if transaction is not None else None) or item.get("matched_transaction_id")

  if booked_transaction_id:
    tx_update = await repository.fetch(
      ctx.session,
      """
        UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), is_business = true, category = 'uncategorized'
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {"je": str(journal_entry["id"]), "id": booked_transaction_id, "c": ctx.company_id},
    )
    if tx_update.error is not None:
      extension_log.error("[invoice-inbox/book-direct] Transaction link failed:", tx_update.error)

  # The FK marks the item resolved; status stays 'received' (terminal state is encoded by the links). The existing
  # match is kept when the caller sent no transaction_id.
  item_update = await repository.fetch(
    ctx.session,
    """
      UPDATE invoice_inbox_items SET created_journal_entry_id = CAST(:je AS uuid), matched_transaction_id = CAST(:tx AS uuid)
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """,
    {"je": str(journal_entry["id"]), "tx": booked_transaction_id, "id": item_id, "c": ctx.company_id},
  )
  if item_update.error is not None:
    return respond({"error": _message(item_update.error)}, 500)

  return respond({"data": {"journal_entry": journal_entry, "inbox_item_id": item_id, "transaction_id": transaction["id"] if transaction is not None else None}})


# ── POST /items/bulk-book ─────────────────────────────────────────────────────────────────────────────────────────


async def bulk_book(request: Request, ctx: ExtensionContext | None) -> Response:
  """ "Bokför valda" (Modell B): each selected item booked against its matched bank transaction with one shared
  category + VAT treatment, individual verifikat; ineligible items are skipped, not errored."""
  if ctx is None:
    return unauthorized()
  try:
    body = zod_output(await _parsed(request, BulkBookInboxSchema))
  except BodyError as e:
    return respond({"error": e.message}, 400)

  result = await categorize_core.bulk_book_matched_inbox_items(ctx.session, ctx.user_id, ctx.company_id, body)
  booked, skipped = result["booked"], result["skipped"]
  return respond({"data": {"booked_count": len(booked), "skipped_count": len(skipped), "booked": booked, "skipped": skipped}})


# ── POST /items/:id/suggest-booking ───────────────────────────────────────────────────────────────────────────────


async def suggest_booking(request: Request, ctx: ExtensionContext | None) -> Response:
  """What this underlag would be booked as. Read-only and never authoritative: derived on demand from the matched
  transaction (never stored), through build_transaction_entry_lines, the function the commit path uses, so what is
  shown cannot drift from what gets posted."""
  if ctx is None:
    return unauthorized()
  item_id = path_id(request)
  if not item_id:
    return respond({"error": "Missing id"}, 400)

  fetched = await repository.fetch(
    ctx.session,
    """
      SELECT id, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id FROM invoice_inbox_items
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """,
    {"id": item_id, "c": ctx.company_id},
  )
  if fetched.error is not None:
    ctx.log.error("suggest-booking: inbox lookup failed", {"itemId": item_id, "error": _message(fetched.error)})
    return respond({"error": "Kunde inte läsa posten"}, 500)
  item = fetched.first
  if item is None:
    return respond({"error": "Posten hittades inte"}, 404)

  # Already resolved: a suggestion beside a posted verifikat invites double-booking.
  if item.get("created_journal_entry_id") or item.get("created_supplier_invoice_id"):
    return respond({"data": {"source": "already_booked", "lines": [], "confidence": None}})
  if not item.get("matched_transaction_id"):
    # No amount we trust, no settlement account, no learned counterparty: the UI asks the user to match first.
    return respond({"data": {"source": "no_transaction", "lines": [], "confidence": None}})

  tx_fetched = await repository.fetch(
    ctx.session,
    "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(item["matched_transaction_id"]), "c": ctx.company_id},
  )
  if tx_fetched.error is not None:
    ctx.log.error("suggest-booking: transaction lookup failed", {"itemId": item_id, "error": _message(tx_fetched.error)})
    return respond({"error": "Kunde inte läsa transaktionen"}, 500)
  if tx_fetched.first is None:
    return respond({"error": "Transaktionen hittades inte"}, 404)
  tx = pg_row(tx_fetched.first)

  # Booking the bank line elsewhere stamps the transaction and leaves the inbox row unstamped.
  if tx.get("journal_entry_id"):
    return respond({"data": {"source": "already_booked", "lines": [], "confidence": None}})

  # Everything an empty proposal can still say about the matched bank row: its kronor amount and the day it moved.
  tx_sek_signed = resolve_sek_amount_or_null(tx["amount"], tx.get("amount_sek"), tx.get("currency"), tx.get("exchange_rate"))
  tx_summary = {"amount_sek": to_double(round_ore(tx_sek_signed)), "date": tx["date"]} if tx_sek_signed is not None else None

  def empty_proposal_extras(settlement_account: str) -> dict[str, Any]:
    return {"entry_date": tx["date"], "transaction": tx_summary, "fallback_lines": build_fallback_kontering_lines(tx, settlement_account)}

  try:
    settings_row = (
      await repository.fetch(ctx.session, "SELECT entity_type, vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": ctx.company_id})
    ).first
    # Resolved, never defaulted: a guessed form proposes the wrong owner and course accounts.
    entity_type = await resolve_company_entity_type(ctx.session, ctx.company_id, settings_row.get("entity_type") if settings_row else None)
    settlement_account = await resolve_settlement_account(
      ctx.session, ctx.company_id, tx.get("cash_account_id"), create_logger("invoice-inbox.suggest-booking"), tx.get("currency")
    )
    # evaluate_mapping_rules applies the settlement account itself; a non-registered company gets no moms line.
    mapping = await evaluate_mapping_rules(
      ctx.session, ctx.company_id, tx, entity_type, settlement_account, settings_row.get("vat_registered") if settings_row else None
    )

    # The engine's default (6991 at confidence 0.1) is "no idea", reported as no_mapping.
    confidence = mapping.get("confidence")
    is_placeholder = not mapping.get("rule") and not mapping.get("template_id") and confidence is not None and to_double(confidence) <= 0.1
    if is_placeholder or not mapping.get("debit_account") or not mapping.get("credit_account"):
      return respond({"data": {"source": "no_mapping", "lines": [], "confidence": confidence, **empty_proposal_extras(settlement_account)}})

    # The rule branch computes VAT in the transaction's own currency while every other line is in SEK, which
    # understates ingående moms on a non-SEK row by the rate: withheld until the engine is fixed.
    sek_amount = tx.get("amount_sek")
    is_foreign = tx.get("currency") != "SEK" and sek_amount is not None and abs(to_double(sek_amount)) != abs(to_double(tx["amount"]))
    if mapping.get("rule") and is_foreign:
      ctx.log.info("suggest-booking: withheld a rule-branch proposal on a foreign-currency row", {"itemId": item_id, "currency": tx.get("currency")})
      return respond({"data": {"source": "currency_unsupported", "lines": [], "confidence": None, **empty_proposal_extras(settlement_account)}})

    # A line's bag is part of what would be posted: a multi-line template tags its business lines one by one.
    lines = []
    for line in build_transaction_entry_lines(tx, mapping):
      out = {
        "account_number": line["account_number"],
        "debit_amount": line["debit_amount"],
        "credit_amount": line["credit_amount"],
        "description": line.get("line_description") or "",
      }
      if line.get("dimensions"):
        out["dimensions"] = line["dimensions"]
      lines.append(out)

    rule = mapping.get("rule")
    return respond(
      {
        "data": {
          # template_id marks a static library template; a learned counterparty template sets neither field.
          "source": "mapping_rule" if rule else "booking_template" if mapping.get("template_id") else "counterparty_template",
          "lines": lines,
          "confidence": mapping.get("confidence"),
          "requires_review": mapping.get("requires_review"),
          "direction_mismatch": mapping.get("direction_mismatch") or False,
          "risk_level": mapping.get("risk_level"),
          "description": mapping.get("description"),
          "rule_name": rule.get("rule_name") if rule else None,
          "template_id": mapping.get("template_id"),
          "dimensions": mapping.get("dimensions"),
          # The day the money moved decides the period the entry lands in.
          "entry_date": tx["date"],
        }
      }
    )
  except Exception as err:
    ctx.log.warn("suggest-booking failed", {"itemId": item_id, "error": error_message(err)})
    # Not an error the user did anything about: the empty proposal, on the 1930 default (the settlement account may
    # be what threw).
    return respond({"data": {"source": "no_mapping", "lines": [], "confidence": None, **empty_proposal_extras("1930")}})


# ── GET /purchases ────────────────────────────────────────────────────────────────────────────────────────────────


async def purchases(_request: Request, ctx: ExtensionContext | None) -> Response:
  """Purchases still missing their underlag, with where the supplier keeps its invoices. Read-only; the predicate is
  the receipt hunt's, so the page and the nightly run agree on what "missing its receipt" means."""
  if ctx is None:
    return unauthorized()
  try:
    found = await fetch_purchases_without_underlag(ctx.session, ctx.company_id)
    out = []
    for p in found:
      # lookup_portal answers None for salary and tax, which have no invoice to fetch.
      portal = lookup_portal(p.get("merchant_name") or p.get("description"))
      out.append(
        {
          "id": p["id"],
          "date": p["date"],
          "description": p["description"],
          "merchant_name": p["merchant_name"],
          "amount": p["amount"],
          "currency": p["currency"],
          "amount_sek": p["amount_sek"],
          "portal": {"vendor": portal.vendor, "url": portal.url, "note": portal.note} if portal is not None else None,
        }
      )
    return respond({"data": {"count": len(found), "purchases": out}})
  except Exception as err:
    ctx.log.error("purchases lookup failed", {"error": error_message(err)})  # noqa: TRY400 - the TS logged the message
    return respond({"error": "Kunde inte hämta köpen"}, 500)
