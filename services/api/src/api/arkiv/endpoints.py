# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""The Arkiv routes (ports of src/app/api/arkiv/**/route.ts, arkiv.api.01), at Accounted's paths minus /api:

  GET  /arkiv/agreements            the agreements derived from the company's documents
  GET  /arkiv/agreements/{id}       one agreement's page
  GET  /arkiv/documents             the Arkiv table, a search in it, or one page of a folder
  GET  /arkiv/documents/folders     the folders of the Dokument tree with their counts
  GET  /arkiv/documents/{id}        one document's record page
  GET  /arkiv/facts                 the live facts of the company, an agreement or a party
  POST /arkiv/facts/{id}/revert     roll a fact back to the one it replaced
  GET  /arkiv/findings              the open findings of the nightly lint
  POST /arkiv/findings/{id}         close a finding
  GET  /arkiv/history               what has happened to the company's documents
  GET  /arkiv/review                what Arkiv asks a person about
  GET  /arkiv/search                the archive searched for a person

The routes of the brain (extraction, facts, agreements, findings) answer 404 outside its rollout, or leave its parts
out where the shelf has an answer of its own.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.agent import service as agent
from api.arkiv import folders, repository
from api.arkiv import service as arkiv
from api.arkiv.history import list_archive_history
from api.arkiv.predicates import PREDICATE_LABELS
from api.arkiv.schemas import CloseFindingBody, DocumentsQuery, FactsQuery, FoldersQuery, RevertFactBody, SearchQuery
from api.arkiv.search import SearchItem, SearchKind, as_search_kind, search_records
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.db_error import db_error
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_regex import js_re
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import js_trim
from api.companies.facts import revert_company_fact
from api.documents.deletion import can_delete_document, offers_document_delete, read_document_delete_pins
from api.documents.locked_period import fill_type_from_classification, has_stored_pages, is_booked_row
from api.documents.read.lanes import needs_read_on_demand, read_lane_for
from api.documents.read.search import search_document_pages
from api.documents.repository import Fetched
from api.money import to_double

router = APIRouter(tags=["arkiv"])


def _json(body: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(body), status_code=status_code)


def _error(message: Any, status_code: int) -> JSONResponse:
  return JSONResponse({"error": message}, status_code=status_code)


def _not_found() -> JSONResponse:
  return _error("Not found", 404)


def _failed(err: Any) -> JSONResponse:
  return _error(get_error_message(err), 500)


def _first_error(*reads: Fetched) -> dict[str, Any] | None:
  return next((r.error for r in reads if r.error is not None), None)


def _number(value: Any) -> float | None:
  return None if value is None else to_double(value)


def _page_of(sources: Mapping[str, Any], field: str | None) -> int | None:
  source = sources.get(field) if field else None
  return source.get("page") if source else None


def _label(predicate: str) -> str:
  return PREDICATE_LABELS.get(predicate, predicate)


def _is_live(fact: Mapping[str, Any]) -> bool:
  return fact["sys_to"] is None and fact["rank"] != "deprecated" and fact["status"] == "confirmed"


def _fact_source(fact: Mapping[str, Any]) -> dict[str, Any]:
  first = (fact["sources"] or [{}])[0] or {}
  document_id = fact["source_document_id"] or first.get("document_id")
  return {"document_id": str(document_id) if document_id else None, "page": first.get("page"), "quote": first.get("quote")}


# ── Agreements ──────────────────────────────────────────────────────────────────────────────────────────────────

_LIST_AMOUNT_FIELDS = ("monthly_rent", "monthly_fee", "instalment_amount", "principal", "fee_amount")


def _next_payment(rows: Sequence[Mapping[str, Any]], today: str) -> dict[str, Any] | None:
  """The next expected payment; with none ahead the latest missed one, else whatever is ahead. `rows` are in due order."""
  ahead = [o for o in rows if o["due_on"] >= today]
  row = next((o for o in ahead if o["status"] == "expected"), None) or next((o for o in reversed(rows) if o["status"] == "missed"), None)
  row = row or next(iter(ahead), None)
  return {**{k: row[k] for k in ("due_on", "currency", "status", "kind")}, "amount": _number(row["amount"])} if row else None


@router.get("/arkiv/agreements", summary="List the archive's agreements", response_model=None)
@with_route_context("arkiv.agreements")
async def list_agreements(ctx: RouteContext) -> Response:
  """The company's agreements as derived from its documents: what each one costs and how often, the next expected
  payment and whether it arrived, the dates in Viktiga datum, and the source page. `duplicate`: the nightly lint found
  another agreement read from another file with the same kind, counterparty, amount and start."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _not_found()
  today = today_iso_stockholm()
  found = await repository.document_agreements(ctx.session, ctx.company_id)
  if found.error is not None:
    return _failed(found.error)
  agreements = found.rows
  if not agreements:
    return _json({"data": []})

  parties = await repository.party_names(ctx.session, [a["counterparty_party_id"] for a in agreements if a["counterparty_party_id"]])
  obligations = await repository.live_obligations(ctx.session, [a["id"] for a in agreements])
  deadlines = await repository.agreement_deadlines(ctx.session, ctx.company_id)
  documents = await repository.file_names(ctx.session, [a["source_document_id"] for a in agreements])
  duplicates = await repository.open_duplicate_findings(ctx.session, ctx.company_id)
  if error := _first_error(parties, obligations, deadlines, documents, duplicates):
    return _failed(error)

  duplicate_ids = {str(i) for f in duplicates.rows for i in f["detail"].get("agreement_ids") or []}
  party_name = {p["id"]: p["display_name"] for p in parties.rows}
  file_name = {d["id"]: d["file_name"] for d in documents.rows}
  deadline_by_key = {d["source_key"]: {"due_date": d["due_date"], "title": d["title"]} for d in deadlines.rows}
  obligations_of: dict[Any, list[dict[str, Any]]] = {}
  for o in obligations.rows:
    obligations_of.setdefault(o["agreement_id"], []).append(o)

  items = []
  for a in agreements:
    sources = a["sources"]
    page_field = next((f for f in (*_LIST_AMOUNT_FIELDS, *sources) if _page_of(sources, f) is not None), None)
    key = f"agreement:{a['id']}"
    items.append(
      {
        **{k: a[k] for k in ("id", "kind", "title", "status", "currency", "period", "starts_on", "ends_on")},
        "counterparty": {"party_id": a["counterparty_party_id"], "name": party_name.get(a["counterparty_party_id"]) or a["counterparty_name"]},
        "amount": _number(a["amount"]),
        "next_payment": _next_payment(obligations_of.get(a["id"], []), today),
        "notice_deadline": deadline_by_key.get(f"{key}:notice"),
        "end_deadline": deadline_by_key.get(f"{key}:end") or deadline_by_key.get(f"{key}:maturity"),
        "source": {"document_id": a["source_document_id"], "file_name": file_name.get(a["source_document_id"], ""), "page": _page_of(sources, page_field)},
        "duplicate": str(a["id"]) in duplicate_ids,
      }
    )
  return _json({"data": items})


# The field whose excerpt the page shows: the money first, then what the agreement is about.
_RECORD_AMOUNT_FIELDS = (
  "monthly_rent",
  "monthly_fee",
  "instalment_amount",
  "principal",
  "fee_amount",
  "premium_amount",
  "investment_amount",
  "monthly_salary",
  "amount",
  "parties_summary",
  "subject",
  "service_description",
  "cover_description",
  "employee_name",
)

# The fields each derived deadline was computed from, so it can point at its page.
_DEADLINE_FIELDS: dict[str, tuple[str, ...]] = {
  "notice": ("notice_months", "notice_period", "ends_on"),
  "end": ("ends_on",),
  "maturity": ("maturity_on", "term_months"),
  "amortisation_start": ("amortisation_free_months", "disbursed_on"),
  "closing": ("closing_on",),
}


def _deadline_page(sources: Mapping[str, Any], source_key: str | None) -> int | None:
  fields = _DEADLINE_FIELDS.get((source_key or "").split(":")[-1], ())
  return next((page for f in fields if (page := _page_of(sources, f))), None)


def _agreement_fact(f: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "fact_id": f["id"],
    "label": _label(f["predicate"]),
    **{k: f[k] for k in ("predicate", "value_text", "valid_from", "valid_to", "sys_from", "sys_to", "rank", "source_kind")},
    "source": _fact_source(f),
  }


@router.get("/arkiv/agreements/{id}", summary="An agreement's page", response_model=None)
@with_route_context("arkiv.agreement")
async def get_agreement(ctx: RouteContext, id: str) -> Response:
  """The agreement page: its facts with sources, the source excerpt, expected payments, the dates in Viktiga datum, the
  fact history, and what refers to it."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _not_found()
  found = await repository.document_agreement(ctx.session, ctx.company_id, id)
  if found.error is not None:
    return _failed(found.error)
  a = found.first
  if a is None:
    return _not_found()

  party = await repository.party_names(ctx.session, [a["counterparty_party_id"]] if a["counterparty_party_id"] else [])
  facts = await repository.agreement_facts(ctx.session, ctx.company_id, id)
  obligations = await repository.obligations_since(ctx.session, id, f"{int(today_iso_stockholm()[:4]) - 1}-01-01")
  deadlines = await repository.agreement_deadlines(ctx.session, ctx.company_id, str(a["id"]))
  links = await repository.agreement_links(ctx.session, id)
  if error := _first_error(party, facts, obligations, deadlines, links):
    return _failed(error)

  document_ids = list(dict.fromkeys([a["source_document_id"], *(link["document_id"] for link in links.rows)]))
  documents = await repository.file_names(ctx.session, document_ids)
  asset_links = await repository.linked_assets(ctx.session, document_ids)
  if error := _first_error(documents, asset_links):
    return _failed(error)
  asset_ids = [link["asset_id"] for link in asset_links.rows if link["asset_id"]]
  assets = await repository.asset_names(ctx.session, asset_ids)
  if assets.error is not None:
    return _failed(assets.error)

  file_name = {d["id"]: d["file_name"] for d in documents.rows}
  asset_name = {x["id"]: x["name"] for x in assets.rows}
  link_of: dict[Any, dict[str, Any]] = {}
  for link in links.rows:
    link_of.setdefault(link["document_id"], link)
  sources = a["sources"]
  source_field = next((f for f in _RECORD_AMOUNT_FIELDS if sources.get(f)), None) or next(iter(sources), None)
  source = (sources.get(source_field) if source_field else None) or {}

  view = {
    **{k: a[k] for k in ("id", "kind", "title", "status", "starts_on", "ends_on", "currency", "period")},
    "counterparty": {"party_id": a["counterparty_party_id"], "name": party.first["display_name"] if party.first else a["counterparty_name"]},
    "amount": _number(a["amount"]),
    "source": {
      "document_id": a["source_document_id"],
      "file_name": file_name.get(a["source_document_id"], ""),
      "page": source.get("page"),
      "field": source_field,
      "quote": source.get("quote"),
    },
    "facts": [_agreement_fact(f) for f in facts.rows if _is_live(f)],
    "history": [_agreement_fact(f) for f in facts.rows if f["sys_to"] is not None or f["rank"] == "deprecated"],
    "obligations": [
      {
        **{k: o[k] for k in ("id", "kind", "due_on", "currency", "status", "direction", "transaction_id")},
        "amount": _number(o["amount"]),
        "estimate": o["amount_is_estimate"],
      }
      for o in obligations.rows
    ],
    "deadlines": [{**{k: d[k] for k in ("id", "title", "due_date", "status")}, "page": _deadline_page(sources, d["source_key"])} for d in deadlines.rows],
    "assets": [{"asset_id": asset_id, "label": asset_name.get(asset_id, "")} for asset_id in asset_ids],
    "documents": [
      {
        "document_id": document_id,
        "file_name": file_name.get(document_id, ""),
        "basis": link_of[document_id]["basis"] if document_id in link_of else "proven",
        "method": link_of[document_id]["method"] if document_id in link_of else "derived",
      }
      for document_id in document_ids
    ],
    "verifikat_count": sum(1 for d in documents.rows if d["journal_entry_id"]),
  }
  return _json({"data": view})


# ── Documents ───────────────────────────────────────────────────────────────────────────────────────────────────

# Who the document is from when it names no counterparty: the authority that issued it.
_ISSUER = {
  "registration.bolagsverket": "Bolagsverket",
  "filing.bolagsverket": "Bolagsverket",
  "decision.skatteverket": "Skatteverket",
  "tax_account_statement": "Skatteverket",
}

# A folder page is small: the tree shows the first rows and fetches more on request.
_FOLDER_PAGE_MAX = 200

_COUNTERPARTY_FIELDS = (
  "counterparty_name",
  "landlord_name",
  "lessor_name",
  "lender_name",
  "provider_name",
  "insurer_name",
  "investor_name",
  "customer_name",
  "supplier_name",
  "merchant_name",
  "issuer_name",
  "employee_name",
  "company_name",
)
_AMOUNT_FIELDS = (
  "total_amount",
  "monthly_rent",
  "monthly_fee",
  "principal",
  "fee_amount",
  "premium_amount",
  "investment_amount",
  "monthly_salary",
  "net_result",
  "closing_balance",
  "amount",
)


def _settled(payload: Mapping[str, Any], names: Sequence[str]) -> Any:
  """The first of the fields that has a canonical value."""
  return next((v for n in names if (v := (payload.get(n) or {}).get("normalized")) is not None), None)


def _document_row(
  d: Mapping[str, Any], payload: Mapping[str, Any], agreement: Mapping[str, Any] | None, entry: Mapping[str, Any] | None, expected: int
) -> dict[str, Any]:
  doc_type = d["doc_type"]
  counterparty = agreement["counterparty_name"] if agreement else None
  if counterparty is None:
    counterparty = _ISSUER.get(doc_type) or _settled(payload, _COUNTERPARTY_FIELDS)
  amount = _number(agreement["amount"]) if agreement and agreement["amount"] is not None else _settled(payload, _AMOUNT_FIELDS)
  currency = agreement["currency"] if agreement else _settled(payload, ("currency", "rent_currency"))
  # A person is asked only about what the model read and could not name; a document with no type yet is still being read
  # and typed. Never for a booked document: the verifikat already says what it is, and nothing types it in the background.
  loose = d["admission_state"] == "admitted" and not is_booked_row(dict(d))
  return {
    "document_id": d["id"],
    **{k: d[k] for k in ("created_at", "file_name", "mime_type", "file_size_bytes", "doc_type", "page_count")},
    "title": arkiv.document_title(doc_type=doc_type, file_name=d["file_name"], payload=payload, agreement_title=agreement["title"] if agreement else None),
    # A booked document is dated by its verifikat when the document itself carries no date.
    "document_date": arkiv.document_date(doc_type, payload) or (entry["entry_date"] if entry else None),
    "counterparty": counterparty,
    "amount": amount,
    "currency": currency if currency is not None else ("SEK" if amount is not None else None),
    # An agreement's amount recurs: monthly, quarterly, yearly; None for a one-off or a non-agreement.
    "period": agreement["period"] if agreement else None,
    "linked": {
      "journal_entry_id": d["journal_entry_id"],
      "voucher": format_voucher(entry) if entry else None,
      "agreement_id": agreement["id"] if agreement else None,
      "expected": expected,
      "held": d["admission_state"] == "held",
      "unclassified": loose and doc_type == "other",
      "reading": loose and doc_type is None,
    },
    "href": f"/arkiv/avtal/{agreement['id']}" if agreement else f"/arkiv/dokument/{d['id']}",
  }


@router.get("/arkiv/documents", summary="List the archive's documents", response_model=None)
@with_route_context("arkiv.documents")
async def list_archive_documents(request: Request, ctx: RouteContext) -> Response:
  """The Arkiv table (`?q=&year=&limit=`): every admitted document with its type, counterparty, amount and what it is
  tied to. `q` searches page text and file names. `folder` pages one folder of the Dokument tree over the whole archive
  (`?folder=&year=&offset=&limit=`), newest document date first, with `next_offset` for the next page."""
  try:
    query = validate_query(request.query_params, DocumentsQuery, log=ctx.log, operation="arkiv.documents")
  except ValidationFailed as failed:
    return failed.response
  sent = query.model_dump(exclude_unset=True)
  q, year, limit, offset = sent.get("q"), sent.get("year"), int(query.limit), int(query.offset)
  year = int(year) if year is not None else None
  folder = folders.as_folder_key(sent["folder"]) if sent.get("folder") else None
  if sent.get("folder") and folder is None:
    return _error("Okänd mapp.", 400)

  # One folder, one page: the database orders and pages over the whole archive, and the rows keep that order.
  page_order: list[str] | None = None
  next_offset: int | None = None
  if folder is not None:
    page_size = min(limit, _FOLDER_PAGE_MAX)
    mode, types = folders.folder_query(folder)
    # One more than asked says whether there is a next page without a count.
    page = await repository.folder_page(ctx.session, ctx.company_id, mode, types, year, offset, page_size + 1)
    if page.error is not None:
      return _failed(page.error)
    next_offset = offset + page_size if len(page.rows) > page_size else None
    page_order = [str(r["id"]) for r in page.rows[:page_size]]
    if not page_order:
      return _json({"data": [], "next_offset": None})

  search_ids: list[str] | None = None
  if q and len(q) >= 2:
    try:
      pages = await search_document_pages(ctx.session, ctx.company_id, q, limit)
    except Exception as err:
      return _failed(err)
    names = await repository.documents_named(ctx.session, ctx.company_id, q, limit)
    if names.error is not None:
      return _failed(names.error)
    search_ids = list(dict.fromkeys([*(str(p["document_id"]) for p in pages), *(str(d["id"]) for d in names.rows)]))
    if not search_ids:
      return _json({"data": []})

  # The ids the rows are read by: the search hits, the folder page, or both.
  wanted = search_ids if page_order is None else (page_order if search_ids is None else [i for i in page_order if i in set(search_ids)])
  read = await repository.archive_documents(ctx.session, ctx.company_id, wanted, limit if page_order is None else len(page_order))
  if read.error is not None:
    return _failed(read.error)
  docs = read.rows
  if not docs:
    return _json({"data": []} if page_order is None else {"data": [], "next_offset": next_offset})
  # A document tied to a closed or locked period keeps its type on the classification (api.documents.locked_period).
  await fill_type_from_classification(ctx.session, docs)

  # Extractions and agreements are the brain's records: outside it the row is the document, its type and its verifikat.
  ids = [d["id"] for d in docs] if arkiv.is_arkiv_brain_enabled(ctx.company_id) else []
  extractions = await repository.current_payloads(ctx.session, ids)
  agreements = await repository.agreements_from_documents(ctx.session, ids)
  entries = await repository.entry_vouchers(ctx.session, [d["journal_entry_id"] for d in docs if d["journal_entry_id"]])
  expected = await repository.expected_payment_counts(ctx.session, [a["id"] for a in agreements.rows])
  if error := _first_error(extractions, agreements, entries, expected):
    return _failed(error)
  payload_of = {e["document_id"]: e["payload"] for e in extractions.rows}
  agreement_of = {a["source_document_id"]: a for a in agreements.rows}
  entry_of = {e["id"]: e for e in entries.rows}
  expected_of = {e["agreement_id"]: e["n"] for e in expected.rows}

  rows = []
  for d in docs:
    # The brain's reading when there is one; the inbox's Underlag reading otherwise.
    payload = payload_of.get(d["id"])
    agreement = agreement_of.get(d["id"])
    rows.append(
      _document_row(
        d,
        payload if payload is not None else arkiv.underlag_payload(d["extracted_data"], d["doc_type"]),
        agreement,
        entry_of.get(d["journal_entry_id"]),
        expected_of.get(agreement["id"], 0) if agreement else 0,
      )
    )

  if page_order is not None:
    # The database already filtered the year and ordered the page; keep its order.
    position = {id_: i for i, id_ in enumerate(page_order)}
    rows.sort(key=lambda r: position[str(r["document_id"])])
    return _json({"data": rows, "next_offset": next_offset})

  def dated(r: Mapping[str, Any]) -> str:
    return r["document_date"] or r["created_at"].isoformat()[:10]

  shown = [r for r in rows if year is None or dated(r).startswith(str(year))]
  shown.sort(key=lambda r: (dated(r), r["created_at"]), reverse=True)
  return _json({"data": shown})


@router.get("/arkiv/documents/folders", summary="The archive's folders", response_model=None)
@with_route_context("arkiv.documents.folders")
async def document_folders(request: Request, ctx: RouteContext) -> Response:
  """The Dokument tree's folders with their counts and type mix over the whole archive (`?year=`). Each folder then
  loads its own rows, page by page."""
  try:
    query = validate_query(request.query_params, FoldersQuery, log=ctx.log, operation="arkiv.documents.folders")
  except ValidationFailed as failed:
    return failed.response
  year = query.model_dump(exclude_unset=True).get("year")
  counts = await repository.folder_counts(ctx.session, ctx.company_id, int(year) if year is not None else None)
  if counts.error is not None:
    return _failed(counts.error)
  found = folders.folders_from_counts(counts.rows)
  return _json({"data": {"total": sum(f["count"] for f in found), "folders": found}})


def _link_view(link: Mapping[str, Any], party_name: Mapping[Any, str], agreement: Mapping[str, Any] | None) -> dict[str, Any]:
  label = href = None
  if link["party_id"]:
    label, href = party_name.get(link["party_id"]), f"/parties?party={link['party_id']}"
  elif link["agreement_id"]:
    label, href = agreement["title"] if agreement else None, f"/arkiv/avtal/{link['agreement_id']}"
  elif link["asset_id"]:
    href = "/assets"
  return {"link_id": link["id"], **{k: link[k] for k in ("target_kind", "target_id", "basis", "method")}, "label": label, "href": href}


@router.get("/arkiv/documents/{id}", summary="A document's record", response_model=None)
@with_route_context("arkiv.document")
async def get_archive_document(ctx: RouteContext, id: str) -> Response:
  """One document as a record page needs it: what it is, every extracted field with its page and quote, the facts it
  established (with history), what it is tied to, and the agreement it made, if any. `deletable`: exactly where DELETE
  /documents/{id} would take it, by the same rule over the same pins."""
  found = await repository.document_record(ctx.session, ctx.company_id, id)
  # A failed read is raised with its SQLSTATE: with_route_context answers it in the canonical envelope.
  if found.error is not None:
    raise db_error(found.error)
  d = found.first
  if d is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)

  classified = await repository.current_classification(ctx.session, id)
  entries = await repository.entry_vouchers(ctx.session, [d["journal_entry_id"]] if d["journal_entry_id"] else [])
  # The reading, the facts, the links and the agreement are the brain's: outside it the record is the document, its type
  # and its verifikat.
  extracted = facts = links = agreements = Fetched(rows=[])
  if arkiv.is_arkiv_brain_enabled(ctx.company_id):
    extracted = await repository.current_extraction(ctx.session, id)
    facts = await repository.document_facts(ctx.session, ctx.company_id, id)
    links = await repository.document_links(ctx.session, id)
    agreements = await repository.agreements_from_documents(ctx.session, [d["id"]])
  parties = await repository.party_names(ctx.session, [link["party_id"] for link in links.rows if link["party_id"]])
  if error := _first_error(classified, extracted, facts, links, agreements, entries, parties):
    raise db_error(error)

  classification, extraction, agreement, entry = classified.first, extracted.first, agreements.first, entries.first
  party_name = {p["id"]: p["display_name"] for p in parties.rows}
  # A document tied to a closed or locked period keeps its type on the classification and its pages without a stamp
  # (api.documents.locked_period): shown typed and read all the same.
  doc_type = d["doc_type"]
  if doc_type is None and is_booked_row(d) and classification:
    doc_type = classification["doc_type"]
  if not d["pages_read_at"]:
    read_state = "read" if await has_stored_pages(ctx.session, id) else "unread"
  elif not d["read_error"]:
    read_state = "read"
  elif d["read_error"].startswith("partial:"):
    read_state = "partial"
  else:
    read_state = "unread" if needs_read_on_demand(d) else "skipped"
  # The same pins the delete itself reads, only for a document the verifikat half of the rule lets go.
  pins = await read_document_delete_pins(ctx.session, ctx.company_id, d["id"]) if can_delete_document(d) else None
  payload = extraction["payload"] if extraction else arkiv.underlag_payload(d["extracted_data"], doc_type)

  view = {
    "document_id": d["id"],
    **{k: d[k] for k in ("file_name", "mime_type", "created_at", "page_count", "admission_state")},
    "title": arkiv.document_title(doc_type=doc_type, file_name=d["file_name"], payload=payload, agreement_title=agreement["title"] if agreement else None),
    "doc_type": doc_type,
    "read": {"state": read_state, "lane": read_lane_for(d)},
    "journal_entry": {"id": entry["id"], "voucher": format_voucher(entry)} if entry else None,
    "deletable": pins is not None and offers_document_delete(d, pins),
    "classification": classification,
    # The rows of a receipt or invoice as the Underlag reader saw them; empty for anything else.
    "line_items": [
      {
        "description": item.get("description") if item.get("description") is not None else "",
        "quantity": item.get("quantity"),
        "unit_price": item.get("unitPrice"),
        "line_total": item.get("lineTotal"),
        "vat_rate": item.get("vatRate"),
      }
      for item in (d["extracted_data"] or {}).get("lineItems") or []
      if isinstance(item, dict)
    ],
    "record": {
      "extraction_id": extraction["id"],
      **{k: extraction[k] for k in ("schema_type", "pass", "review_fields")},
      "fields": [
        {
          "field": name,
          "label": name,
          "value": f.get("normalized") if f.get("normalized") is not None else f.get("value"),
          **{k: f.get(k) for k in ("page", "quote", "confidence")},
          "under_review": name in extraction["review_fields"],
        }
        for name, f in extraction["payload"].items()
      ],
    }
    if extraction
    else None,
    "facts": [
      {
        "fact_id": f["id"],
        "label": _label(f["predicate"]),
        **{k: f[k] for k in ("predicate", "value_text", "valid_from", "sys_from", "source_kind")},
        "superseded_by": f["sys_to"] is not None,
      }
      for f in facts.rows
    ],
    "links": [_link_view(link, party_name, agreement) for link in links.rows],
    "agreement": {"id": agreement["id"], "title": agreement["title"]} if agreement else None,
  }
  return _json({"data": view})


# ── Facts ───────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/arkiv/facts", summary="List live facts", response_model=None)
@with_route_context("arkiv.facts")
async def list_facts(request: Request, ctx: RouteContext) -> Response:
  """The live facts about the company (or, with `subject_kind` and `subject_id`, an agreement or party), each with its
  source and how many earlier readings it replaced."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _not_found()
  try:
    query = validate_query(request.query_params, FactsQuery, log=ctx.log, operation="arkiv.facts")
  except ValidationFailed as failed:
    return failed.response
  subject_id = str(ctx.company_id) if query.subject_kind == "company" else query.model_dump(exclude_unset=True).get("subject_id")
  if not subject_id:
    return _error("subject_id krävs.", 400)

  found = await repository.subject_facts(ctx.session, ctx.company_id, query.subject_kind, subject_id)
  if found.error is not None:
    return _failed(found.error)
  documents = await repository.file_names(ctx.session, [f["source_document_id"] for f in found.rows if f["source_document_id"]])
  if documents.error is not None:
    return _failed(documents.error)
  file_name = {str(d["id"]): d["file_name"] for d in documents.rows}
  earlier = Counter(f["predicate"] for f in found.rows if f["sys_to"] is not None or f["rank"] == "deprecated")
  items = []
  for f in filter(_is_live, found.rows):
    source = _fact_source(f)
    items.append(
      {
        "fact_id": f["id"],
        "label": _label(f["predicate"]),
        **{k: f[k] for k in ("predicate", "value_text", "valid_from", "valid_to", "sys_from", "source_kind")},
        "source": {**source, "file_name": file_name.get(source["document_id"]) if source["document_id"] else None},
        "earlier_readings": earlier[f["predicate"]],
      }
    )
  return _json({"data": items})


@router.post("/arkiv/facts/{id}/revert", summary="Revert a fact", response_model=None)
@with_route_context("arkiv.fact.revert", require_write=True)
async def revert_fact(request: Request, ctx: RouteContext, id: str) -> Response:
  """`{ reason }`: the fact is deprecated with the reason and the fact it replaced comes back as the live value. Nothing
  is deleted."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _not_found()
  try:
    body = await validate_body(request, RevertFactBody, log=ctx.log, operation="arkiv.fact.revert")
  except ValidationFailed as failed:
    return failed.response
  found = await repository.fact_rank(ctx.session, ctx.company_id, id)
  if found.error is not None:
    return _failed(found.error)
  if found.first is None:
    return _not_found()
  if found.first["rank"] == "deprecated":
    return _error("Faktumet är redan avfärdat.", 409)
  try:
    async with ctx.session.begin_nested():
      reinstated = await revert_company_fact(ctx.session, found.first["id"], f"{body.reason} ({ctx.user.id})")
  except Exception as err:
    ctx.log.error("fact revert failed", fact=id, reason=str(err))  # noqa: TRY400 (logged as the TS logged it)
    return _error("Faktumet kunde inte återställas. Försök igen.", 500)
  ctx.log.info("fact reverted by person", fact=id, reinstated=str(reinstated) if reinstated else None)
  return _json({"data": {"fact_id": id, "reinstated_fact_id": reinstated}})


# ── Findings ────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/arkiv/findings", summary="List open findings", response_model=None)
@with_route_context("arkiv.findings")
async def list_findings(ctx: RouteContext) -> Response:
  """The open findings of the nightly lint, warnings first and then the newest, for the Granska page and the Att göra
  row. The review page asks this on every load: outside the rollout there are no findings, and that is the answer, an
  empty list and not a 404."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _json({"data": []})
  found = await repository.open_findings(ctx.session, ctx.company_id)
  return _failed(found.error) if found.error is not None else _json({"data": found.rows})


@router.post("/arkiv/findings/{id}", summary="Close a finding", response_model=None)
@with_route_context("arkiv.finding", require_write=True)
async def close_finding(request: Request, ctx: RouteContext, id: str) -> Response:
  """A person closes a finding: `applied` after acting on it (a settings mismatch is applied through PUT /settings
  first, so the deadline regeneration there runs), or `dismissed` to stop seeing it. A dismissed finding stays closed
  even when the nightly lint still sees it."""
  if not arkiv.is_arkiv_brain_enabled(ctx.company_id):
    return _not_found()
  try:
    body = await validate_body(request, CloseFindingBody, log=ctx.log, operation="arkiv.finding")
  except ValidationFailed as failed:
    return failed.response
  note = body.model_dump(exclude_unset=True).get("note")
  status = "dismissed" if body.resolution == "dismissed" else "resolved"
  closed = await repository.close_finding(ctx.session, ctx.company_id, id, status=status, resolution=body.resolution, note=note, user_id=ctx.user.id)
  if closed.error is not None:
    return _failed(closed.error)
  finding = closed.first
  if finding is None:
    return _not_found()
  if finding["kind"] == "document_expected":
    arkiv.capture_arkiv_event(
      "arkiv_missing_resolved",
      {
        "companyId": str(ctx.company_id),
        "userId": str(ctx.user.id),
        "rule": finding["detail"].get("rule"),
        "resolution": body.resolution,
        "note": note,
        "by": "person",
      },
    )
  return _json({"data": {"finding_id": id, "status": status}})


# ── History ─────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/arkiv/history", summary="The archive's history", response_model=None)
@with_route_context("arkiv.history")
async def archive_history(ctx: RouteContext) -> Response:
  """What has happened to the company's documents, newest first, from the logs that already exist."""
  try:
    events = await list_archive_history(ctx.session, ctx.company_id, 200)
  except Exception as err:
    ctx.log.error("archive history failed", reason=str(err))  # noqa: TRY400 (logged as the TS logged it)
    return _failed(err)
  return _json({"data": {"events": events}})


# ── Review ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _review_document(d: Mapping[str, Any], c: Mapping[str, Any] | None) -> dict[str, Any]:
  """ReviewDocument (src/lib/arkiv/questions.ts): the document with the classification that made it a question."""
  read = c or {}
  return {
    "document_id": d["id"],
    **{k: d[k] for k in ("file_name", "created_at", "page_count")},
    "title": arkiv.document_title(doc_type=d["doc_type"], file_name=d["file_name"], payload=None),
    "doc_type": read.get("doc_type") if read.get("doc_type") is not None else d["doc_type"],
    **{k: read.get(k) for k in ("confidence", "relevance", "relevance_reason", "addressed_to", "summary", "suggested_type")},
  }


def _field_review(d: Mapping[str, Any], pending: Mapping[str, Any]) -> dict[str, Any]:
  """FieldReviewDocument: the fields a person must confirm, each with the check that failed (None when the two readings
  disagreed) and the readings to choose between."""
  payload, failures = pending["payload"], pending["validation"] or []
  return {
    "document_id": d["id"],
    **{k: d[k] for k in ("file_name", "created_at", "page_count", "doc_type")},
    "title": arkiv.document_title(doc_type=d["doc_type"], file_name=d["file_name"], payload=payload),
    "schema_type": pending["schema_type"],
    "review_fields": pending["review_fields"],
    "questions": [
      {
        "field": field,
        "check": next((c.get("check") for c in failures if c.get("field") == field), None),
        "readings": (payload.get(field) or {}).get("readings") or [],
      }
      for field in pending["review_fields"]
    ],
  }


@router.get("/arkiv/review", summary="The archive's questions", response_model=None)
@with_route_context("arkiv.review")
async def review(ctx: RouteContext) -> Response:
  """The review queues: documents held at the door ("rör det här bolaget?"), admitted documents whose type the model
  could not settle, and records with fields a person must confirm. The first two work wherever the Dokument section is
  open; field questions come from the brain. A document on a verifikat is never asked about: the booking already says
  what it is. 404 where neither is on."""
  brain = arkiv.is_arkiv_brain_enabled(ctx.company_id)
  if not brain and not arkiv.is_arkiv_section_enabled(ctx.company_id):
    return _not_found()

  held = await repository.held_documents(ctx.session, ctx.company_id)
  unsure = await repository.unsure_classifications(ctx.session, ctx.company_id)
  if error := _first_error(held, unsure):
    return _failed(error)
  by_document = {c["document_id"]: c for c in unsure.rows}
  held_ids = {d["id"] for d in held.rows}
  loose = await repository.loose_documents_since(ctx.session, ctx.company_id, [i for i in by_document if i not in held_ids], agent.review_since())
  if loose.error is not None:
    return _failed(loose.error)
  data: dict[str, Any] = {
    "held": [_review_document(d, by_document.get(d["id"])) for d in held.rows],
    "unclassified": [_review_document(d, c) for d in loose.rows if (c := by_document[d["id"]])["relevance"] == "relevant"],
    "fields": [],
  }
  if brain:
    pending = await repository.extractions_to_confirm(ctx.session, ctx.company_id)
    pending_of = {p["document_id"]: p for p in pending.rows}
    documents = await repository.review_documents(ctx.session, ctx.company_id, list(pending_of))
    if error := _first_error(pending, documents):
      return _failed(error)
    data["fields"] = [_field_review(d, pending_of[d["id"]]) for d in documents.rows]
  return _json({"data": data})


# ── Search ──────────────────────────────────────────────────────────────────────────────────────────────────────

_MARKDOWN = js_re(r"[#*_`]+")
_SPACES = js_re(r"\s+")


def clean_passage(passage: str) -> str:
  """Page text is kept as markdown; a passage shown to a person loses the markers and the line breaks, never the <b>
  marks."""
  return js_trim(_SPACES.sub(" ", _MARKDOWN.sub("", passage)))


def _inline_href(document_id: str, page: int | None) -> str:
  return f"/api/documents/{document_id}/inline{f'#page={page}' if page else ''}"


def _search_hit(item: SearchItem, titled: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
  id_ = item["record_ref"].split(":", 1)[1]
  hit: dict[str, Any] = {"record_ref": item["record_ref"], "kind": item["kind"], "title": item["title"], "subtitle": None, "snippet": None, "page": None}
  if item["kind"] == "document":
    title, file_name = titled.get(id_, (item["title"], item["title"]))
    page = item["page"]
    return {
      **hit,
      "title": title,
      # The file name when it says something the title does not (a duplicate upload, a scan).
      "subtitle": None if file_name.startswith(title) else file_name,
      "snippet": clean_passage(item["snippet"]) if item["snippet"] else None,
      "page": page,
      "href": f"/arkiv/dokument/{id_}{f'?page={page}' if page else ''}",
      "source_href": _inline_href(id_, page),
    }
  if item["kind"] == "agreement":
    return {**hit, "snippet": item["snippet"], "href": f"/arkiv/avtal/{id_}", "source_href": None}
  # A fact has no page of its own: it opens where it was read from; one read off the ledger or the registers is the hit
  # itself.
  document_id = item["document_id"]
  return {
    **hit,
    "href": f"/arkiv/dokument/{document_id}" if document_id else None,
    "source_href": _inline_href(document_id, None) if document_id else None,
  }


@router.get("/arkiv/search", summary="Search the archive", response_model=None)
@with_route_context("arkiv.search")
async def search(request: Request, ctx: RouteContext) -> Response:
  """The archive searched for a person (`?q=&kinds=&limit=`): the retrieval the agent tool uses, presented for a page. A
  document hit is titled the way the table titles it, not by its file name, and every hit has the record to open and,
  for a page hit, the original file at that page."""
  try:
    query = validate_query(request.query_params, SearchQuery, log=ctx.log, operation="arkiv.search")
  except ValidationFailed as failed:
    return failed.response
  asked = query.model_dump(exclude_unset=True).get("kinds")
  kinds: list[SearchKind] = []
  for name in asked.split(",") if asked else []:
    kind = as_search_kind(js_trim(name))
    if kind is None:
      return _error("Okänd typ av post.", 400)
    kinds.append(kind)

  # Agreements and facts are the brain's records: outside it, the documents are the whole archive.
  brain = arkiv.is_arkiv_brain_enabled(ctx.company_id)
  try:
    items = await search_records(ctx.session, ctx.company_id, query.q, kinds=kinds if brain else ["document"], limit=query.limit)
  except Exception as err:
    return _failed(err)

  # A page hit is titled like the table titles it: "Hyresavtal Kvarnen AB", not "IMG_7485.jpg".
  ids = [i["document_id"] for i in items if i["kind"] == "document"]
  documents = await repository.titled_documents(ctx.session, ctx.company_id, ids)
  extractions = await repository.current_payloads(ctx.session, ids if brain else [])
  agreements = await repository.agreements_from_documents(ctx.session, ids if brain else [])
  if error := _first_error(documents, extractions, agreements):
    return _failed(error)
  payload_of = {e["document_id"]: e["payload"] for e in extractions.rows}
  agreement_title = {a["source_document_id"]: a["title"] for a in agreements.rows}
  titled = {
    str(d["id"]): (
      arkiv.document_title(doc_type=d["doc_type"], file_name=d["file_name"], payload=payload_of.get(d["id"]), agreement_title=agreement_title.get(d["id"])),
      d["file_name"],
    )
    for d in documents.rows
  }

  hits = [_search_hit(i, titled) for i in items]
  arkiv.capture_arkiv_event(
    "arkiv_searched",
    {
      "companyId": str(ctx.company_id),
      "userId": str(ctx.user.id),
      "kinds": kinds or "all",
      "query_length": len(query.q.encode("utf-16-le", "surrogatepass")) // 2,
      "hits": len(hits),
    },
  )
  return _json({"data": {"query": query.q, "hits": hits, "count": len(hits)}})
