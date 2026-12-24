"""The receipt hunt: pair unbooked card purchases with receipts the company already holds, and stage each pairing for
a human to approve. Port of src/lib/receipt-hunt/hunt.ts (purchasing.api.05, ported early by purchasing.api.01 for
POST /receipt-hunt/run and the expenses.receipt_hunt actor).

Reads and one write; every judgement lives in select.py. Nothing here books anything: the staged operation is
attach_document_to_transaction, whose executor links the document to the transaction and leaves the journal alone.
Candidates are *unbooked* transactions; posted verifikat missing underlag are the verifikat_missing_document
worklist's.

The TS ran on the service client (mail_connections has no RLS policies); every read and write here names the company.
"""

import math
from collections.abc import Sequence
from typing import Any, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.dates import add_months_iso, today_iso_stockholm
from api.common.js_json import js_to_number
from api.common.observability.trace_column import trace_id_column, write_with_trace_id
from api.documents.core_receipt_matcher import normalize_for_match
from api.documents.inbox_item_state import WHERE_INBOX_ITEM_OPEN
from api.expenses.receipt_hunt import adjudicate as adjudicator
from api.expenses.receipt_hunt import ingest as ingester
from api.expenses.receipt_hunt import mail_intelligence
from api.expenses.receipt_hunt.fx import attach_sek_totals
from api.expenses.receipt_hunt.select import (
  CERTAIN_CONFIDENCE,
  MAX_PROPOSALS_PER_RUN,
  UNCERTAIN_FLOOR,
  HuntPoolItem,
  HuntTransaction,
  SuppressionSets,
  can_have_email_receipt,
  pair_key,
  receipt_identity,
  select_proposals,
  worth_fetching,
)
from api.mail import service as mail
from api.settings import settings
from api.supplier_invoices.rows import insert_rows

# Smallest purchase worth hunting a receipt for, in kronor: a cost boundary, not a compliance threshold.
MIN_AMOUNT_SEK = 100

# How far back a purchase may be and still be hunted.
LOOKBACK_MONTHS = 12

# Actor label shown wherever a staged operation names its origin.
HUNT_ACTOR_LABEL = "Kvittojakten"

# Purchases to search the mailboxes for in one run (largest first; the rest wait for tomorrow).
MAX_MAIL_SEARCHES_PER_RUN = 15

# Hits pulled per merchant before the model is asked to choose: recall is won by loosening retrieval.
MAX_CANDIDATES_PER_MERCHANT = 25

# Mails per extraction call: one malformed reply costs a chunk, not the run.
MAILS_PER_EXTRACTION_CALL = 25

_OPERATION_TYPE = "attach_document_to_transaction"

# Statuses that mean "this purchase already has a live or settled proposal".
_CLAIMED_STATUSES = ("pending", "committing", "committed")


def _positive_setting(raw: str, default: int) -> float:
  """`Number(process.env.X)`, kept when finite and positive."""
  parsed = js_to_number(raw) if raw else math.nan
  return parsed if math.isfinite(parsed) and parsed > 0 else default


def max_receipts_per_run() -> float:
  """Receipts fetched in one run (RECEIPT_HUNT_MAX_RECEIPTS, default 25)."""
  return _positive_setting(settings.RECEIPT_HUNT_MAX_RECEIPTS, 25)


def max_mails_read_per_run() -> float:
  """Mails read by the model in one run (RECEIPT_HUNT_MAX_MAILS, default 40): the real cost boundary."""
  return _positive_setting(settings.RECEIPT_HUNT_MAX_MAILS, 40)


class MailHuntSummary(TypedDict):
  searchable: int
  searched: int
  withCandidates: int
  ingested: int
  searchFailures: int
  candidates: list[dict[str, Any]]


class HuntCompanyResult(TypedDict):
  companyId: str
  candidates: int
  poolSize: int
  proposed: int
  skippedNoOwner: NotRequired[bool]
  proposals: NotRequired[list[dict[str, Any]]]
  mail: NotRequired[MailHuntSummary | None]


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def fetch_candidate_transactions(session: AsyncSession, company_id: str) -> list[HuntTransaction]:
  """Purchases with no receipt that nobody has booked yet, from MIN_AMOUNT_SEK up in kronor: `amount_sek` when the row
  carries one, else its own `amount` (on a USD or EUR cash account `amount` is in that currency, crm#1785). The agent
  worklist reads every purchase without underlag instead: this floor is the nightly hunt's own cost bound."""
  rows = await _rows(
    session,
    """SELECT id::text AS id, company_id::text AS company_id, date, description, merchant_name, amount, currency, amount_sek, exchange_rate
         FROM open_bank_rows
        WHERE company_id = CAST(:c AS uuid) AND document_id IS NULL AND amount < 0
          AND (amount_sek <= :max_amount OR (amount_sek IS NULL AND amount <= :max_amount))
          AND date >= CAST(CAST(:since AS text) AS date)
        ORDER BY id ASC""",
    {"c": company_id, "max_amount": -MIN_AMOUNT_SEK, "since": add_months_iso(today_iso_stockholm(), -LOOKBACK_MONTHS)},
  )
  return rows  # type: ignore[return-value]


async def _fetch_pool(session: AsyncSession, company_id: str) -> tuple[list[HuntPoolItem], dict[str, str]]:
  """Unconsumed inbox items whose document is still free to attach (a document anchored to a verifikat is
  räkenskapsinformation; the executor would refuse to move it). Loaded once per company."""
  attachments = await _rows(
    session,
    """SELECT id::text AS id, file_name FROM document_attachments
        WHERE company_id = CAST(:c AS uuid) AND is_current_version = true AND journal_entry_id IS NULL ORDER BY id ASC""",
    {"c": company_id},
  )
  file_names = {a["id"]: a["file_name"] or "underlag" for a in attachments}
  items = await _rows(
    session,
    f"""SELECT id::text AS id, document_id::text AS document_id, extracted_data, channel_context FROM invoice_inbox_items
        WHERE company_id = CAST(:c AS uuid) AND document_id IS NOT NULL{WHERE_INBOX_ITEM_OPEN} ORDER BY id ASC""",
    {"c": company_id},
  )
  pool = [i for i in items if i["document_id"] is not None and i["document_id"] in file_names]
  return pool, file_names  # type: ignore[return-value]


async def _fetch_suppression(session: AsyncSession, company_id: str) -> SuppressionSets:
  """What this company has already been asked, so it is never asked twice: derived from pending_operations history (a
  rejection is the durable "no"; a receipt already offered to one purchase is spoken for across runs)."""
  rows = await _rows(
    session,
    """SELECT id::text AS id, status, params FROM pending_operations
        WHERE company_id = CAST(:c AS uuid) AND operation_type = :t AND status = ANY(CAST(:s AS text[])) ORDER BY id ASC""",
    {"c": company_id, "t": _OPERATION_TYPE, "s": [*_CLAIMED_STATUSES, "rejected"]},
  )
  claimed_tx: set[str] = set()
  claimed_docs: set[str] = set()
  rejected: set[str] = set()
  for row in rows:
    params = row["params"] if isinstance(row["params"], dict) else {}
    tx_id = params.get("transaction_id")
    doc_id = params.get("document_id")
    if not tx_id:
      continue
    if row["status"] == "rejected":
      if doc_id:
        rejected.add(pair_key(tx_id, doc_id))
    else:
      claimed_tx.add(tx_id)
      if doc_id:
        claimed_docs.add(doc_id)
  return {"claimedTransactionIds": claimed_tx, "claimedDocumentIds": claimed_docs, "rejectedPairs": rejected}


async def _resolve_owner_user_id(session: AsyncSession, company_id: str) -> str | None:
  """The member to hang the staged operation on: the owner, else any member; None when the company has none."""
  members = await _rows(
    session,
    "SELECT user_id::text AS user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid) ORDER BY role ASC LIMIT 50",
    {"c": company_id},
  )
  if not members:
    return None
  owner = next((m for m in members if m["role"] == "owner"), None)
  return (owner or members[0])["user_id"]


def _title(proposal: dict[str, Any], file_name: str, tx: HuntTransaction) -> str:
  counterparty = proposal.get("merchant_name") or tx.get("merchant_name") or tx.get("description") or "okänd motpart"
  return f"Koppla underlag: {file_name} → {counterparty}"


def _preview(proposal: dict[str, Any], file_name: str, tx: HuntTransaction) -> dict[str, Any]:
  """The AttachDocumentPreview payload; existing_document_is_rakenskapsinformation is set explicitly (absent reads as
  potentially destructive)."""
  return {
    "transaction_description": tx.get("description"),
    "transaction_amount": tx.get("amount"),
    "transaction_currency": tx.get("currency") or "SEK",
    "transaction_date": tx.get("date"),
    "document_file_name": file_name,
    "document_vendor_name": proposal.get("merchant_name"),
    "document_amount": proposal.get("total_amount"),
    "document_currency": proposal.get("currency"),
    "document_invoice_date": proposal.get("receipt_date"),
    "will_overwrite_existing": False,
    "existing_document_file_name": None,
    "existing_document_is_rakenskapsinformation": False,
    "match_confidence": proposal.get("confidence"),
    "match_reasons": proposal.get("matchReasons"),
  }


async def hunt_company(session: AsyncSession, company_id: str, run_id: str, options: dict[str, Any] | None = None) -> HuntCompanyResult:
  """Hunt one company: what it looked at and what it proposed. `run_id` ties every proposal of one run together.
  options: limit, searchMail (off by default), mailSearchLimit, maxMails, maxReceipts, dryRun."""
  opts = options or {}
  limit = opts.get("limit", MAX_PROPOSALS_PER_RUN)
  dry_run = bool(opts.get("dryRun", False))
  search_mail = bool(opts.get("searchMail", False))
  mail_search_limit = opts.get("mailSearchLimit", MAX_MAIL_SEARCHES_PER_RUN)
  max_receipts = opts.get("maxReceipts", max_receipts_per_run())
  max_mails = opts.get("maxMails", max_mails_read_per_run())

  transactions = await fetch_candidate_transactions(session, company_id)
  suppression = await _fetch_suppression(session, company_id)
  if not transactions:
    return {"companyId": company_id, "candidates": 0, "poolSize": 0, "proposed": 0}

  # Ingesting a receipt needs an owner to attribute the document to.
  user_id = await _resolve_owner_user_id(session, company_id)

  # Mail is harvested BEFORE the pool is read, so a receipt fetched tonight is paired tonight.
  mail_summary: MailHuntSummary | None = None
  if search_mail:
    try:
      mail_summary = await _harvest_receipts_from_mail(
        session,
        company_id,
        user_id,
        [t for t in transactions if t["id"] not in suppression["claimedTransactionIds"]],
        mail_search_limit,
        dry_run,
        max_receipts,
        max_mails,
      )
    finally:
      # Cached messages carry their bodies and must not outlive the run that read them.
      mail.release_mail_search_cache()

  raw_pool, file_names = await _fetch_pool(session, company_id)
  # A foreign receipt's number never appears on the statement: resolved into kronor, the matcher can weigh it.
  pool = await attach_sek_totals(session, raw_pool)

  base: HuntCompanyResult = {"companyId": company_id, "candidates": len(transactions), "poolSize": len(pool), "proposed": 0}
  if search_mail:
    base["mail"] = mail_summary
  if not pool:
    return base

  # The whole band the formula can speak to: what it is sure of goes through, what it is not gets a second opinion.
  scored = select_proposals(transactions, pool, suppression, limit, UNCERTAIN_FLOOR)
  certain = [p for p in scored if p["confidence"] >= CERTAIN_CONFIDENCE]
  uncertain = [p for p in scored if p["confidence"] < CERTAIN_CONFIDENCE]

  # Adjudicated on a dry run too: a provkörning shows exactly what a real run would propose.
  by_id = {t["id"]: t for t in transactions}
  verdicts = await adjudicator.adjudicate(
    [
      {
        "key": f"{p['transaction_id']}::{p['document_id']}",
        "purchase": {
          "description": by_id[p["transaction_id"]].get("merchant_name") or by_id[p["transaction_id"]].get("description") or "",
          "amount": abs(float(by_id[p["transaction_id"]].get("amount") or 0)),
          "currency": by_id[p["transaction_id"]].get("currency") or "SEK",
          "date": by_id[p["transaction_id"]].get("date") or "",
        },
        "receipt": {
          "vendor": p.get("merchant_name"),
          "total": p.get("total_amount"),
          "currency": p.get("currency"),
          "sekTotal": p.get("sek_total"),
          "date": p.get("receipt_date"),
          "fileName": file_names.get(p["document_id"]),
        },
        "confidence": p["confidence"],
        "matchReasons": p["matchReasons"],
      }
      for p in uncertain
    ]
  )
  accepted = {v["key"]: v["reason"] for v in verdicts}
  # The verdict replaces the arithmetic's reasons (it is what a human checks); the score stays as computed.
  adjudicated = [
    {**p, "matchReasons": [accepted[f"{p['transaction_id']}::{p['document_id']}"]], "wasAdjudicated": True}
    for p in uncertain
    if f"{p['transaction_id']}::{p['document_id']}" in accepted
  ]

  proposals = [*certain, *adjudicated]
  if not proposals:
    return base
  if dry_run:
    return {**base, "proposed": len(proposals), "proposals": proposals}
  if not user_id:
    return {**base, "skippedNoOwner": True}

  risk_level = agent.get_risk_level(_OPERATION_TYPE)
  rows = []
  for proposal in proposals:
    tx = by_id[proposal["transaction_id"]]
    file_name = file_names.get(proposal["document_id"]) or "underlag"
    provenance = proposal.get("mailProvenance")
    preview = _preview(proposal, file_name, tx)
    # Where it came from, when the hunt fetched it out of a mailbox (undefined keys are dropped, as JSON drops them).
    for key, value in (("mail_mailbox", "mailbox"), ("mail_subject", "subject"), ("mail_from", "from")):
      if provenance is not None and provenance.get(value) is not None:
        preview[key] = provenance[value]
    rows.append(
      {
        "company_id": company_id,
        "user_id": user_id,
        "operation_type": _OPERATION_TYPE,
        "title": _title(proposal, file_name, tx),
        "params": {"transaction_id": proposal["transaction_id"], "document_id": proposal["document_id"]},
        "preview_data": preview,
        "actor_type": "cron",
        "actor_label": HUNT_ACTOR_LABEL,
        "risk_level": risk_level,
        "agent_metadata": {
          "source": "receipt_hunt_mail" if provenance is not None else "receipt_hunt",
          "run_id": run_id,
          "inbox_item_id": proposal["inbox_item_id"],
          "confidence": proposal["confidence"],
          "match_reasons": proposal["matchReasons"],
          # Which instrument decided: the arithmetic alone, or a second opinion.
          "decided_by": "adjudicator" if proposal.get("wasAdjudicated") else "matcher",
        },
      }
    )

  async def stage(trace_id: str | None) -> dict[str, Any]:
    # The request (usually the cron run) that staged them.
    inserted = await insert_rows(session, "pending_operations", [{**row, **trace_id_column(trace_id)} for row in rows], returning="id")
    error = inserted.error
    return {"error": None if error is None else {"code": pg_error_code(error), "message": pg_error_message(error)}}

  error = (await write_with_trace_id(stage))["error"]
  if error is not None:
    raise RuntimeError(f"Failed to stage receipt-hunt proposals: {error['message']}")
  return {**base, "proposed": len(rows)}


async def _fetch_already_held(session: AsyncSession, company_id: str) -> set[str]:
  """Vendor, total and date of every receipt the hunt has already filed, so the same purchase arriving as an invoice
  in one mail and a receipt in another is not fetched twice. The identity written at filing time wins."""
  rows = await _rows(
    session,
    "SELECT extracted_data, channel_context FROM invoice_inbox_items WHERE company_id = CAST(:c AS uuid) AND source = 'mail_hunt' ORDER BY id ASC",
    {"c": company_id},
  )
  held: set[str] = set()
  for row in rows:
    stored = row["channel_context"] if isinstance(row["channel_context"], dict) else {}
    if stored.get("receipt_identity"):
      held.add(stored["receipt_identity"])
      continue
    data = row["extracted_data"] if isinstance(row["extracted_data"], dict) else {}
    key = receipt_identity(
      {
        "vendor": (data.get("supplier") or {}).get("name"),
        "amount": (data.get("totals") or {}).get("total"),
        "currency": (data.get("invoice") or {}).get("currency"),
        "date": (data.get("invoice") or {}).get("invoiceDate"),
      }
    )
    if "::file::" in key:
      continue
    held.add(key)
  return held


async def _harvest_receipts_from_mail(
  session: AsyncSession,
  company_id: str,
  user_id: str | None,
  purchases: Sequence[HuntTransaction],
  limit: int,
  dry_run: bool,
  max_receipts: float,
  max_mails: float,
) -> MailHuntSummary:
  """Ask the connected mailboxes about the purchases nothing in Underlag explained: read-only and bounded, largest
  amounts first, an empty summary when no mail-search service or mailbox is connected."""
  summary: MailHuntSummary = {"searchable": 0, "searched": 0, "withCandidates": 0, "ingested": 0, "searchFailures": 0, "candidates": []}
  if not mail.mail_search_is_configured() or not purchases:
    return summary

  # Salary and tax runs are the largest outgoing rows and can have no emailed receipt.
  eligible = sorted(
    (t for t in purchases if can_have_email_receipt(t.get("merchant_name") or t.get("description")) and t.get("amount") is not None and t.get("date")),
    key=lambda t: -abs(float(t["amount"])),  # type: ignore[arg-type]
  )
  summary["searchable"] = len(eligible)
  searchable = eligible[: int(limit)]
  if not searchable:
    return summary
  summary["searched"] = len(searchable)

  # Retrieval is deterministic: the amount in every format, or the merchant tokens. A broad query is cheap.
  by_message: dict[str, dict[str, Any]] = {}
  retrieved_by: dict[str, list[HuntTransaction]] = {}
  for tx in searchable:
    found = await mail.search_mail(
      company_id,
      {
        "merchant": normalize_for_match(tx.get("merchant_name") or tx.get("description") or ""),
        "amount": abs(float(tx["amount"])),  # type: ignore[arg-type]
        "currency": tx.get("currency") or "SEK",
        "date": tx["date"],
        "useDateWindow": False,
        "limit": MAX_CANDIDATES_PER_MERCHANT,
      },
    )
    # One refusal is enough to make "found nothing" a lie.
    summary["searchFailures"] += mail.mail_search_failure_count() or 0
    for c in found:
      by_message.setdefault(c["messageId"], c)
      retrieved_by.setdefault(c["messageId"], []).append(tx)
  if not by_message:
    return summary

  mails = list(by_message.values())[: int(max_mails)]
  to_review = [
    {
      "messageId": c["messageId"],
      "mailbox": c.get("mailbox"),
      "subject": c.get("subject"),
      "from": c.get("from"),
      "receivedAt": c.get("receivedAt"),
      "bodyText": c.get("bodyText"),
      "attachmentNames": c.get("attachmentNames") or [],
    }
    for c in mails
  ]
  documents: list[dict[str, Any]] = []
  for i in range(0, len(to_review), MAILS_PER_EXTRACTION_CALL):
    documents.extend(await mail_intelligence.extract_mail_documents(to_review[i : i + MAILS_PER_EXTRACTION_CALL], company_id))  # type: ignore[arg-type]
  if not documents:
    return summary

  # The gate before spending a download, not the match: the real amount comes out of the PDF afterwards.
  wanted = [doc for doc in documents if worth_fetching(doc, searchable, retrieved_by.get(doc["messageId"], []))]
  claimed_files = await _fetch_already_held(session, company_id)
  for doc in wanted:
    candidate = by_message.get(doc["messageId"])
    if candidate is None:
      continue
    file_key = receipt_identity(doc)
    if file_key in claimed_files:
      continue
    claimed_files.add(file_key)
    summary["withCandidates"] += 1
    amount = doc.get("amount")
    summary["candidates"].append(
      {
        "merchant": doc.get("vendor") or "(okänd)",
        "mailbox": candidate.get("mailbox"),
        "subject": candidate.get("subject"),
        "from": candidate.get("from"),
        "receivedAt": candidate.get("receivedAt"),
        "fileName": doc.get("attachmentName"),
        "reason": f"{_js_str(amount) if amount is not None else '?'} {doc.get('currency') or ''} {doc.get('date') or 'utan datum'}",
      }
    )
    # A dry run fetches nothing: no mailbox content is copied anywhere.
    if dry_run or not user_id:
      continue
    attachment_ids: list[str] = candidate.get("attachmentIds") or []
    if not attachment_ids:
      continue
    if summary["ingested"] >= max_receipts:
      break
    names: list[str] = candidate.get("attachmentNames") or []
    at = names.index(doc["attachmentName"]) if doc.get("attachmentName") and doc["attachmentName"] in names else (-1 if doc.get("attachmentName") else 0)
    index = at if at >= 0 else 0
    picked_id = attachment_ids[index] if index < len(attachment_ids) else attachment_ids[0]
    picked_name = names[index] if index < len(names) else (names[0] if names else "")
    ingested = await ingester.ingest_mail_candidate(
      session, company_id, user_id, {**candidate, "attachmentIds": [picked_id], "attachmentNames": [picked_name]}, file_key
    )
    if ingested:
      summary["ingested"] += 1
  return summary


def _js_str(value: Any) -> str:
  from api.common.js_json import js_number

  return js_number(value) if isinstance(value, int | float) else str(value)


def resolve_allowlist(raw: str | None) -> list[str]:
  """Companies the hunt may run for: an explicit allowlist while piloted, fail-safe (unset hunts nobody)."""
  if not raw:
    return []
  return [part.strip() for part in raw.split(",") if part.strip()]
