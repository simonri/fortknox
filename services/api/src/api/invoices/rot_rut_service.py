# ruff: noqa: E501 (the Swedish blocker messages are statutory text, kept whole)
"""Which invoices can go into a ROT/RUT begäran, and recording the begäran (port of src/lib/invoices/rot-rut-service.ts,
ported early by invoicing.api.02).

One implementation behind the payout-file routes and the MCP tool, so the surfaces cannot drift apart. Grön teknik
invoices are listed from the same fetch (list_gron_teknik_candidates) but never enter a HUS file.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.fetch_all import fetch_all_rows
from api.bookkeeping.engine import get_swedish_local_date
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.js_error import js_slice
from api.invoices.gron_teknik_claim import evaluate_gron_teknik_claim
from api.invoices.rot_rut_file import build_rot_rut_file, evaluate_invoice_for_file, is_past_request_deadline
from api.invoices.rot_rut_rules import DEDUCTION_TYPE_LABELS, deduction_kinds_of
from api.invoices.rows import ITEMS_JSON
from api.money import from_double

# Invoice statuses a candidate may carry: partially_paid too, since older payment paths can leave a fully paid
# customer share at partially_paid (evaluate_invoice_for_file decides on the derived customer share).
_CANDIDATE_STATUSES = ("paid", "partially_paid")

# Request statuses where Skatteverkets beslut has been recorded: the claim is finished business, so the invoice is
# deliberately omitted from both lists. Anything else not cancelled/rejected surfaces as ALREADY_REQUESTED.
_DECIDED_REQUEST_STATUSES = ("paid", "partially_paid")

_CUSTOMER_JSON = "(SELECT json_build_object('id', cu.id, 'name', cu.name) FROM customers cu WHERE cu.id = i.customer_id)"


async def _page(session: AsyncSession, sql: str, params: dict[str, Any], from_: int, to: int) -> dict[str, Any]:
  """One `.range(from, to)` page as PostgREST's {data}; a refused read raises its DBAPIError."""
  async with session.begin_nested():
    rows = (await session.execute(text(f"{sql} LIMIT :_limit OFFSET :_offset"), {**params, "_limit": to - from_ + 1, "_offset": from_})).mappings().all()
  return {"data": [pg_row(r) for r in rows]}


async def _fetch_deduction_candidates(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """Every deduction-carrying invoice a list may show, plus the begäran holding each one. By header
  (deduction_total > 0) and by lines (items carrying deduction_type whose header total was never written), so no
  candidate shape is invisible. Every read pages through fetch_all_rows with an id tie-break."""
  c = {"c": str(company_id), "statuses": list(_CANDIDATE_STATUSES)}
  invoice_select = f"SELECT i.*, {ITEMS_JSON} AS items, {_CUSTOMER_JSON} AS customer FROM invoices i"
  base_where = "i.company_id = CAST(:c AS uuid) AND i.document_type = 'invoice' AND i.status = ANY(CAST(:statuses AS text[]))"
  order = " ORDER BY i.paid_at ASC NULLS LAST, i.id ASC"
  try:
    by_header = await fetch_all_rows(
      lambda from_, to: _page(session, f"{invoice_select} WHERE {base_where} AND i.deduction_total > 0{order}", c, from_, to),
      dedupe_by=lambda row: row["id"],
    )
    by_lines = await fetch_all_rows(
      lambda from_, to: _page(
        session,
        f"""{invoice_select} WHERE {base_where}
              AND EXISTS (SELECT 1 FROM invoice_items d WHERE d.invoice_id = i.id AND d.deduction_type IS NOT NULL){order}""",
        c,
        from_,
        to,
      ),
      dedupe_by=lambda row: row["id"],
    )
    active_items = await fetch_all_rows(
      lambda from_, to: _page(
        session,
        """
          SELECT it.id, it.invoice_id, json_build_object('id', r.id, 'name', r.name, 'status', r.status, 'company_id', r.company_id) AS request
            FROM rot_rut_payout_request_items it
            JOIN rot_rut_payout_requests r ON r.id = it.request_id
           WHERE r.company_id = CAST(:c AS uuid) AND r.status NOT IN ('cancelled', 'rejected')
           ORDER BY it.id ASC
        """,
        {"c": str(company_id)},
        from_,
        to,
      ),
      dedupe_by=lambda row: row["id"],
    )
  except DBAPIError as db_error:
    return {"ok": False, "dbError": db_error}

  invoice_by_id: dict[str, dict[str, Any]] = {}
  for row in [*by_header, *by_lines]:
    invoice_by_id.setdefault(row["id"], row)

  # Oldest payment first (the old single-query order), date-less rows last; ties by id.
  def sort_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (str(row["paid_at"]) if row.get("paid_at") else "9999", row["id"])

  invoices = sorted(invoice_by_id.values(), key=sort_key)

  active_request_by_invoice: dict[str, dict[str, Any]] = {}
  for row in active_items:
    request = row.get("request") or {}
    active_request_by_invoice[row["invoice_id"]] = {"name": request.get("name"), "status": request.get("status") or ""}

  return {"ok": True, "invoices": invoices, "activeRequestByInvoice": active_request_by_invoice}


def _already_requested(invoice: Mapping[str, Any], holding_request: Mapping[str, Any]) -> dict[str, Any]:
  """In-flight begäran: the invoice is spoken for, say so instead of vanishing."""
  request_label = f'begäran "{holding_request["name"]}"' if holding_request.get("name") else "en begäran"
  status = holding_request.get("status")
  if status == "generated":
    message = f"Fakturan ingår redan i {request_label} som är skapad men inte uppladdad. Ladda upp filen hos Skatteverket, eller avbryt begäran för att ta med fakturan i en ny fil."
  elif status == "submitted":
    message = f"Fakturan ingår redan i {request_label} som väntar på Skatteverkets beslut."
  else:
    message = f"Fakturan ingår redan i {request_label}."
  return {
    "invoice_id": invoice["id"],
    "invoice_number": invoice.get("invoice_number"),
    "customer_name": (invoice.get("customer") or {}).get("name"),
    "code": "ALREADY_REQUESTED",
    "message": message,
  }


def _blocked_summary(invoice: Mapping[str, Any], blocker: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "invoice_id": invoice["id"],
    "invoice_number": invoice.get("invoice_number"),
    "customer_name": (invoice.get("customer") or {}).get("name"),
    "code": blocker["code"],
    "message": blocker["message"],
  }


def _count_other_kinds(counts: dict[str, int], kinds: Sequence[str]) -> None:
  for kind in kinds:
    counts[kind] = counts.get(kind, 0) + 1


async def list_rot_rut_candidates(session: AsyncSession, company_id: Any, type_: str, today: str | None = None) -> dict[str, Any]:
  """Deduction-carrying invoices evaluated against the file rules: every candidate lands in `eligible` or in `blocked`
  with the exact reason (the other type: NO_DEDUCTION_OF_TYPE; an in-flight begäran: ALREADY_REQUESTED), or is
  counted in `other_type_counts` when its deduction is grön teknik. The single omission is an invoice whose begäran
  has been decided. `today` is Europe/Stockholm: it gates FUTURE_PAYMENT_DATE and the 31 January deadline."""
  today = today if today is not None else get_swedish_local_date()
  fetched = await _fetch_deduction_candidates(session, company_id)
  if not fetched["ok"]:
    return fetched

  eligible: list[dict[str, Any]] = []
  blocked: list[dict[str, Any]] = []
  other_type_counts: dict[str, int] = {}

  for invoice in fetched["invoices"]:
    active_request = fetched["activeRequestByInvoice"].get(invoice["id"])
    # A decided begäran first, before ANY classification: finished business on every tab.
    if active_request and active_request["status"] in _DECIDED_REQUEST_STATUSES:
      continue

    # A grön teknik invoice is counted, not listed: it is requested in its own e-tjänst.
    kinds = deduction_kinds_of(invoice.get("items") or [])
    if kinds and all(kind == "gron_teknik" for kind in kinds):
      _count_other_kinds(other_type_counts, kinds)
      continue

    result = evaluate_invoice_for_file(type_, invoice, today)

    # Wrong-type next: even inside an in-flight begäran, the useful fact under THIS type is the other list.
    if not result["ok"] and result["blocker"]["code"] == "NO_DEDUCTION_OF_TYPE":
      blocked.append(_blocked_summary(invoice, result["blocker"]))
      continue

    if active_request:
      blocked.append(_already_requested(invoice, active_request))
      continue

    if result["ok"]:
      arende = result["value"]["arende"]
      eligible.append(
        {
          "invoice_id": invoice["id"],
          "invoice_number": invoice.get("invoice_number"),
          "customer_name": (invoice.get("customer") or {}).get("name"),
          "personnummer_last4": arende["personnummer_last4"],
          "betalnings_datum": arende["betalnings_datum"],
          "pris_for_arbete": arende["pris_for_arbete"],
          "begart_belopp": arende["begart_belopp"],
        }
      )
    else:
      blocked.append(_blocked_summary(invoice, result["blocker"]))

  return {"ok": True, "eligible": eligible, "blocked": blocked, "other_type_counts": other_type_counts}


async def list_gron_teknik_candidates(session: AsyncSession, company_id: Any, today: str | None = None) -> dict[str, Any]:
  """Grön teknik invoices evaluated with evaluate_gron_teknik_claim; ROT/RUT invoices are counted in
  `other_type_counts`. No begäran row exists for these yet (the request is made in Skatteverkets e-tjänst), so
  `eligible` means "paid and complete", not "not yet requested". Newest payment first."""
  today = today if today is not None else get_swedish_local_date()
  fetched = await _fetch_deduction_candidates(session, company_id)
  if not fetched["ok"]:
    return fetched

  eligible: list[dict[str, Any]] = []
  blocked: list[dict[str, Any]] = []
  other_type_counts: dict[str, int] = {}

  for invoice in fetched["invoices"]:
    active_request = fetched["activeRequestByInvoice"].get(invoice["id"])
    if active_request and active_request["status"] in _DECIDED_REQUEST_STATUSES:
      continue

    kinds = deduction_kinds_of(invoice.get("items") or [])
    if "gron_teknik" not in kinds:
      _count_other_kinds(other_type_counts, kinds)
      continue

    if active_request:
      blocked.append(_already_requested(invoice, active_request))
      continue

    result = evaluate_gron_teknik_claim(invoice, today)
    if not result["ok"]:
      blocked.append(_blocked_summary(invoice, result["blocker"]))
      continue
    claim = result["value"]
    eligible.append(
      {
        "invoice_id": invoice["id"],
        "invoice_number": invoice.get("invoice_number"),
        "customer_name": (invoice.get("customer") or {}).get("name"),
        "personnummer_last4": claim["personnummer_last4"],
        "betalnings_datum": claim["betalnings_datum"],
        "property": claim["property"],
        "installations": claim["installations"],
        "ovrig_kostnad": claim["ovrig_kostnad"],
        "begart_belopp": claim["begart_belopp"],
        "past_deadline": is_past_request_deadline(claim["betalnings_datum"], today),
        "warnings": claim["warnings"],
      }
    )

  # The fetch order is oldest payment first (id-tied); reverse it with the same tie-break.
  eligible.sort(key=lambda e: (e["betalnings_datum"], e["invoice_id"]), reverse=True)

  return {"ok": True, "eligible": eligible, "blocked": blocked, "other_type_counts": other_type_counts}


async def create_rot_rut_payout_request(session: AsyncSession, company_id: Any, user_id: Any, params: Mapping[str, Any]) -> dict[str, Any]:
  """Generate the begäran file for params.invoiceIds and record the request + items. All-or-nothing: any blocked
  invoice rejects the whole call with the per-invoice blockers. The enforce_single_active_rot_rut_request trigger stays
  the authoritative double-request guard (ROT_RUT_INVOICE_CONFLICT). Archiving the file is the caller's.

  params: type, invoiceIds, name?, today?. {ok: True, request, file} | {ok: False, code, blockers?, missingInvoiceIds?}."""
  type_ = params["type"]
  today = params.get("today") or get_swedish_local_date()
  name = js_slice(params["name"] if params.get("name") is not None else f"{DEDUCTION_TYPE_LABELS[type_]['short']} {today}", 16)
  invoice_ids = [str(i) for i in params["invoiceIds"]]

  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(f"""
              SELECT i.*, {ITEMS_JSON} AS items FROM invoices i
               WHERE i.company_id = CAST(:c AS uuid) AND i.document_type = 'invoice' AND i.id = ANY(CAST(:ids AS uuid[]))
               ORDER BY i.created_at, i.id
            """),
            {"c": str(company_id), "ids": invoice_ids},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return {"ok": False, "code": "ROT_RUT_FILE_CREATE_FAILED"}
  invoices = [pg_row(r) for r in rows]
  found_ids = {inv["id"] for inv in invoices}
  missing = [i for i in invoice_ids if i not in found_ids]
  if missing:
    return {"ok": False, "code": "ROT_RUT_REQUEST_NOT_FOUND", "missingInvoiceIds": missing}

  file = build_rot_rut_file(type_=type_, name=name, invoices=invoices, today=today)

  if not file["xml"]:
    return {"ok": False, "code": "ROT_RUT_NO_ELIGIBLE_INVOICES", "blockers": file["blockers"]}
  if file["blockers"]:
    return {"ok": False, "code": "ROT_RUT_INVOICES_BLOCKED", "blockers": file["blockers"]}

  try:
    async with session.begin_nested():
      inserted = (
        (
          await session.execute(
            text("""
              INSERT INTO rot_rut_payout_requests (company_id, user_id, deduction_type, name, status, requested_total, file_name)
              VALUES (CAST(:c AS uuid), CAST(:u AS uuid), :t, :n, 'generated', :total, :f)
              RETURNING *
            """),
            {"c": str(company_id), "u": str(user_id), "t": type_, "n": name, "total": from_double(file["requested_total"]), "f": file["file_name"]},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    return {"ok": False, "code": "ROT_RUT_FILE_CREATE_FAILED"}
  if inserted is None:
    return {"ok": False, "code": "ROT_RUT_FILE_CREATE_FAILED"}
  payout_request = pg_row(inserted)

  items_error: DBAPIError | None = None
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount)
          SELECT CAST(:r AS uuid), x.invoice_id, x.requested_amount
            FROM unnest(CAST(:invoice_ids AS uuid[]), CAST(:amounts AS numeric[])) AS x(invoice_id, requested_amount)
        """),
        {
          "r": payout_request["id"],
          "invoice_ids": [a["invoice_id"] for a in file["arenden"]],
          "amounts": [from_double(a["begart_belopp"]) for a in file["arenden"]],
        },
      )
  except DBAPIError as e:
    items_error = e

  if items_error is not None:
    # Roll back the header row: without items the request is meaningless.
    try:
      async with session.begin_nested():
        await session.execute(text("DELETE FROM rot_rut_payout_requests WHERE id = CAST(:id AS uuid)"), {"id": payout_request["id"]})
    except DBAPIError:
      pass
    conflict = pg_error_code(items_error) == "23505" or "active rot/rut payout request" in pg_error_message(items_error)
    return {"ok": False, "code": "ROT_RUT_INVOICE_CONFLICT" if conflict else "ROT_RUT_FILE_CREATE_FAILED"}

  return {"ok": True, "request": payout_request, "file": file}
