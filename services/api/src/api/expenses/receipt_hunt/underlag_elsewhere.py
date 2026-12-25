"""The invoice a payment verifikat settles, when its underlag is already in the books on the invoice's own verifikat (port of
src/lib/receipt-hunt/underlag-elsewhere.ts).

A payment of a supplier or customer invoice has no receipt of its own: its underlag is the invoice (BFL 5 kap 7 §), which a
mail search can only find a second time. verifikat_without_documents treats the payment as covered when the app itself links
it to the invoice, but a migrated payment carries that link only as the source system's own words: Bokio writes
"Leverantörsfaktura #25601 betald till X (V299)", naming the invoice's verifikat in the source numbering (crm#1584).

This resolves that reference, plus an own payment link whose invoice holds its document on the registration verifikat rather
than in supplier_invoices.document_id, so the worklist can hand over the existing document to copy instead of a mail search.
It only reads: what counts as missing underlag stays verifikat_without_documents' decision.
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.bookkeeping.voucher_plausibility import InvoiceSide, invoice_settled, registers_invoice
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.js_regex import js_re
from api.documents.voucher_ref_resolver import SourceVoucherRef, build_voucher_index, candidates_for_ref, fetch_vouchers_for_numbers, is_live_copy


class UnderlagElsewhere(TypedDict):
  voucher: str  # the invoice's verifikat, as this app numbers it ("V299")
  journal_entry_id: str
  entry_date: str
  document_id: str  # a current document on that verifikat: stage it here with copy: true


# The verifikat the source system names at the end of a description: "(V299)", "(A 31)". A bare number in parentheses is a
# year or a count as often as a verifikat, so the series is required.
_TRAILING_SOURCE_REF = js_re(r"\(([A-Za-zÅÄÖåäö]{1,4})[\s-]*(\d{1,9})\)\s*$")


def _source_ref_in(description: str | None) -> SourceVoucherRef | None:
  match = _TRAILING_SOURCE_REF.search(description or "")
  return {"series": match.group(1), "number": int(match.group(2))} if match else None


async def _fetch_linked_registrations(session: AsyncSession, company_id: Any, payment_ids: list[str]) -> dict[str, dict[str, Any]]:
  """The posted registration verifikat of the supplier invoice each payment is linked to in the app:
  supplier_invoices.payment_journal_entry_id, or a supplier_invoice_payments row for a part payment (which wins)."""
  rows = await session.execute(
    text("""
      SELECT linked.payment, e.id::text AS id, e.entry_date::text AS entry_date, e.voucher_series, e.voucher_number
        FROM (
          SELECT payment_journal_entry_id::text AS payment, registration_journal_entry_id AS registration, 0 AS rank, id
            FROM supplier_invoices
           WHERE company_id = CAST(:c AS uuid) AND payment_journal_entry_id = ANY(CAST(:ids AS uuid[])) AND registration_journal_entry_id IS NOT NULL
          UNION ALL
          SELECT p.journal_entry_id::text, si.registration_journal_entry_id, 1, p.id
            FROM supplier_invoice_payments p JOIN supplier_invoices si ON si.id = p.supplier_invoice_id
           WHERE p.company_id = CAST(:c AS uuid) AND p.journal_entry_id = ANY(CAST(:ids AS uuid[])) AND si.registration_journal_entry_id IS NOT NULL
        ) linked
        LEFT JOIN journal_entries e ON e.id = linked.registration AND e.company_id = CAST(:c AS uuid) AND e.status = 'posted'
       ORDER BY linked.rank, linked.id
    """),
    {"c": str(company_id), "ids": payment_ids},
  )
  # The last link of a payment decides, posted or not, as the TS's Map kept it.
  by_payment = {row["payment"]: dict(row) for row in rows.mappings()}
  return {payment: entry for payment, entry in by_payment.items() if entry["id"] is not None}


async def _resolve_source_refs(session: AsyncSession, company_id: Any, refs: dict[str, tuple[SourceVoucherRef, str]]) -> dict[str, dict[str, Any]]:
  """The verifikat each source reference names: the latest live one carrying it dated on or before the payment. An invoice
  is paid after it is booked, and voucher numbers restart every year, so that is the one the payment means."""
  resolved: dict[str, dict[str, Any]] = {}
  if not refs:
    return resolved
  rows = await fetch_vouchers_for_numbers(session, company_id, [ref["number"] for ref, _ in refs.values()])
  index = build_voucher_index([row for row in rows if is_live_copy(row)])
  for payment_id, (ref, paid_on) in refs.items():
    latest: Mapping[str, Any] | None = None
    for row in candidates_for_ref(index, ref):
      if row["id"] == payment_id or row["entry_date"] > paid_on:
        continue
      if latest is None or row["entry_date"] > latest["entry_date"]:
        latest = row
    if latest is not None:
      resolved[payment_id] = {
        "id": latest["id"],
        "entry_date": latest["entry_date"],
        "voucher_series": latest.get("voucher_series"),
        "voucher_number": latest.get("voucher_number"),
      }
  return resolved


async def _fetch_first_documents(session: AsyncSession, company_id: Any, entry_ids: list[str]) -> dict[str, str]:
  """The first current document on each verifikat, by upload time."""
  rows = await session.execute(
    text("""
      SELECT DISTINCT ON (journal_entry_id) journal_entry_id::text, id::text
        FROM document_attachments
       WHERE company_id = CAST(:c AS uuid) AND is_current_version = true AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
       ORDER BY journal_entry_id, created_at ASC, id ASC
    """),
    {"c": str(company_id), "ids": entry_ids},
  )
  return {row[0]: row[1] for row in rows}


async def resolve_underlag_elsewhere(
  session: AsyncSession, company_id: Any, candidates: Sequence[Mapping[str, Any]], lines_by_entry: Mapping[str, Sequence[Mapping[str, Any]]]
) -> dict[str, UnderlagElsewhere]:
  """For each settlement among `candidates` ({journal_entry_id, entry_date, description}) whose invoice verifikat already
  carries a current document: that verifikat and the document. `lines_by_entry` holds the candidates' own lines.

  The invoice's verifikat comes from the app's own payment link first, and otherwise from the source system's reference in
  the text. A referenced verifikat must register the invoice the payment settles (credit leverantörsskulder for a supplier
  payment, debit kundfordringar for a customer payment): a number that landed on anything else is not the invoice, and its
  document is not this payment's underlag."""
  sides: dict[str, InvoiceSide] = {}
  refs: dict[str, tuple[SourceVoucherRef, str]] = {}
  for candidate in candidates:
    entry_id = candidate["journal_entry_id"]
    side = invoice_settled(lines_by_entry.get(entry_id) or [])
    if side is None:
      continue
    sides[entry_id] = side
    ref = _source_ref_in(candidate["description"])
    if ref is not None:
      refs[entry_id] = (ref, candidate["entry_date"])
  if not sides:
    return {}

  supplier_payments = [entry_id for entry_id, side in sides.items() if side == "supplier"]
  linked = await _fetch_linked_registrations(session, company_id, supplier_payments) if supplier_payments else {}
  # The app's own link wins over the words.
  referenced = {payment: entry for payment, entry in (await _resolve_source_refs(session, company_id, refs)).items() if payment not in linked}

  target_ids = list(dict.fromkeys(entry["id"] for entry in (*linked.values(), *referenced.values())))
  if not target_ids:
    return {}
  lines_by_referenced: dict[str, list[dict[str, Any]]] = {}
  for line in await fetch_lines_by_entry_ids(
    session, list(dict.fromkeys(entry["id"] for entry in referenced.values())), "account_number, debit_amount, credit_amount"
  ):
    lines_by_referenced.setdefault(line["journal_entry_id"], []).append(line)
  documents = await _fetch_first_documents(session, company_id, target_ids)

  targets = dict(linked)
  for payment_id, entry in referenced.items():
    if registers_invoice(lines_by_referenced.get(entry["id"]) or [], sides[payment_id]):
      targets[payment_id] = entry
  return {
    payment_id: {
      "voucher": format_voucher(entry),
      "journal_entry_id": entry["id"],
      "entry_date": entry["entry_date"],
      "document_id": documents[entry["id"]],
    }
    for payment_id, entry in targets.items()
    if entry["id"] in documents
  }
