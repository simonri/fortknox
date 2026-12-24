# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/supplier-voucher-matching.ts (invoicing.api.13): link an existing posted verifikat to a supplier
invoice as its payment row. findMatchingVouchersForSupplierInvoice and the linkSupplierInvoiceToVoucher wrapper are
ported early by invoicing.api.04 (bulk-reconcile-supplier-vouchers needs them); validateVoucherForSupplierInvoiceLink
(the pre-stage validator) by invoicing.api.13.

Used when the GL already contains the verifikat that paid the invoice (an SIE-imported payment voucher, a manual bank
transfer voucher). No journal entry is created: only a supplier_invoice_payments row pointing at the existing entry,
and the invoice's paid/remaining/status advance. WHICH line settles the invoice comes from supplier_settlement_side:
the 244x debit, or the 19xx credit for a kontantmetod invoice with no registration verifikat (issue #2854).

The TS helpers compute on the doubles PostgREST handed them (floats here, `Math.round(x * 100) / 100` as round2), as
the customer side (api.invoices.voucher_matching) does.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.ledger_line_amount import document_currency, ledger_line_side_amount_in
from api.bookkeeping.link_basis import ScopeFreeLinkBasis
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.supplier_invoice_underlag import anchor_supplier_invoice_document
from api.common.format import format_amount
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.invoice_matching import CONFIDENCE, amounts_match_exact, amounts_match_fuzzy, customer_name_matches, description_mentions_reference
from api.invoices.paid_events import emit_supplier_invoice_paid_if_settled
from api.invoices.supplier_settlement_side import SupplierSettlementSide, SupplierSettlementSideName, resolve_supplier_settlement_side
from api.invoices.voucher_matching import (
  AMOUNT_TOLERANCE,
  DATE_PROXIMITY_BUMP,
  DEFAULT_DATE_WINDOW_DAYS,
  EXCLUDED_SOURCE_TYPES,
  LinkOutcome,
  candidate_amount_band,
  is_date_within_days,
  round2,
)
from api.money import to_double
from api.reconciliation.bank_reconciliation import auto_reconcile_transaction_for_linked_voucher
from api.supplier_invoices import service as supplier_invoices_service

log = structlog.get_logger("supplier-voucher-matching")

# Ids per IN list when reading the payment rows of candidate vouchers.
PAYMENT_ROW_CHUNK = 100


class SupplierVoucherCandidate(TypedDict):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str
  ap_debit_amount: Any
  """What this voucher can settle, always positive, in the INVOICE's currency (never the raw SEK ledger column)."""
  settlement_side: SupplierSettlementSideName
  currency: str
  ap_line_currency: str | None
  period_locked: bool
  """True when the voucher's period is closed or locked, and also when that state could not be read."""
  confidence: float
  match_reason: str


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _iso(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


def compute_remaining(invoice: Mapping[str, Any]) -> float:
  """The stored remaining whenever present, including the legitimate 0 of a fully paid invoice."""
  remaining = invoice.get("remaining_amount")
  if remaining is not None and not isinstance(remaining, str):
    return max(0.0, to_double(remaining))
  return max(0.0, round2(_num(invoice.get("total")) - _num(invoice.get("paid_amount"))))


async def _voucher_payment_rows(session: AsyncSession, company_id: Any, journal_entry_ids: list[str]) -> list[dict[str, Any]]:
  """Every payment row pointing at the given vouchers, whichever invoice it belongs to. A failed read is an empty
  chunk, as the TS's ignored `{ data }`."""
  rows: list[dict[str, Any]] = []
  for i in range(0, len(journal_entry_ids), PAYMENT_ROW_CHUNK):
    try:
      async with session.begin_nested():
        found = await session.execute(
          text("""
            SELECT journal_entry_id::text AS journal_entry_id, supplier_invoice_id::text AS supplier_invoice_id, amount, currency
            FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": str(company_id), "ids": journal_entry_ids[i : i + PAYMENT_ROW_CHUNK]},
        )
        rows.extend(dict(r) for r in found.mappings())
    except DBAPIError:
      continue
  return rows


def _bank_credit_capacity(bank_credit: float, voucher_rows: list[dict[str, Any]], invoice_id: str, invoice_currency: str) -> float | None:
  """What a voucher's 19xx credit can still settle for `invoice_id`, or None when it is no candidate: already linked to
  this invoice, carrying rows in another currency (the used part is unreadable), or nothing left."""
  if any(r["supplier_invoice_id"] == invoice_id for r in voucher_rows):
    return None
  if any(("SEK" if r["currency"] is None else r["currency"]) != invoice_currency for r in voucher_rows):
    return None
  used = round2(sum((_num(r["amount"]) for r in voucher_rows), 0.0))
  left = round2(bank_credit - used)
  return left if left > AMOUNT_TOLERANCE else None


async def find_matching_vouchers_for_supplier_invoice(
  session: AsyncSession,
  company_id: Any,
  invoice: Mapping[str, Any],
  *,
  limit: int = 10,
  date_window_days: int | None = None,
  settlement_side: SupplierSettlementSide | None = None,
) -> list[SupplierVoucherCandidate]:
  """Posted journal entries that carry the invoice's settlement side and could plausibly be its payment, best first:
  exact amount + supplier wins, then exact, then fuzzy (±1% capped at 500 SEK), with a small bump for date proximity
  to the due date. `invoice` carries id, supplier_invoice_number, arrival_number, currency, total, paid_amount,
  remaining_amount, due_date and `supplier` ({name})."""
  window = date_window_days if date_window_days is not None else DEFAULT_DATE_WINDOW_DAYS
  remaining_amount = compute_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return []

  settlement = settlement_side or await resolve_supplier_settlement_side(session, company_id, invoice["id"])
  on_bank_credit = settlement.side == "bank_credit"
  amount_column = "credit_amount" if settlement.entry_side == "credit" else "debit_amount"

  due = date.fromisoformat(_iso(invoice["due_date"])[:10])
  date_from = (due - timedelta(days=window)).isoformat()
  date_to = (due + timedelta(days=window)).isoformat()

  # amount_in_currency is the ONLY column quoted in a foreign invoice's currency (debit/credit are always SEK).
  invoice_currency = document_currency(invoice.get("currency"))
  is_foreign = invoice_currency != "SEK"

  def filter_lines(q: EntryLinesQuery) -> EntryLinesQuery:
    scoped = q.where("account_number LIKE :settlement_prefix", settlement_prefix=f"{settlement.account_prefix}%").gt(amount_column, 0)
    if is_foreign:
      return scoped.eq("currency", invoice_currency)
    # Every payout of a kontantmetod company credits 19xx: band the kronor column around the invoice.
    if not on_bank_credit:
      return scoped
    floor, ceil = candidate_amount_band(remaining_amount, _num(invoice.get("total")))
    return scoped.gte(amount_column, floor).lte(amount_column, ceil)

  try:
    async with session.begin_nested():
      lines = await fetch_entry_lines(
        session,
        entry_columns="id, voucher_series, voucher_number, entry_date, description, status, source_type, fiscal_period_id, company_id",
        line_columns="id, journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency",
        filter_entries=lambda q: q.eq("company_id", str(company_id)).eq("status", "posted").gte("entry_date", date_from).lte("entry_date", date_to),
        filter_lines=filter_lines,
      )
  except DBAPIError:
    # A candidate-search failure returns no candidates rather than breaking the reconciliation screen.
    return []

  # Sum the settlement side per voucher across its lines (a samlingsverifikation has one 244x row per supplier).
  by_entry: dict[str, dict[str, Any]] = {}
  for line in lines:
    entry = line.get("journal_entries")
    if not entry:
      continue
    if (entry.get("source_type") or "") in EXCLUDED_SOURCE_TYPES:
      continue
    debit = ledger_line_side_amount_in(line, invoice_currency, settlement.entry_side)
    if debit is None or debit <= 0:
      continue
    key = str(entry["id"])
    if key in by_entry:
      by_entry[key]["total"] += float(debit)
    else:
      by_entry[key] = {"entry": entry, "total": float(debit), "line_currency": line.get("currency")}
  if not by_entry:
    return []

  invoice_id = str(invoice["id"])
  candidate_ids = list(by_entry)
  if on_bank_credit:
    # A 19xx credit says "money left the bank", not "this supplier was paid": every payment row on the voucher counts.
    rows = await _voucher_payment_rows(session, company_id, candidate_ids)
    for entry_id in list(by_entry):
      capacity = _bank_credit_capacity(by_entry[entry_id]["total"], [r for r in rows if r["journal_entry_id"] == entry_id], invoice_id, invoice_currency)
      if capacity is None:
        del by_entry[entry_id]
      else:
        by_entry[entry_id]["total"] = capacity
  else:
    try:
      async with session.begin_nested():
        linked = await session.execute(
          text("""
            SELECT journal_entry_id::text FROM supplier_invoice_payments
            WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:si AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": str(company_id), "si": invoice_id, "ids": candidate_ids},
        )
        already_linked = {je for je in linked.scalars() if je}
    except DBAPIError:
      already_linked = set()
    for entry_id in already_linked:
      by_entry.pop(entry_id, None)
  if not by_entry:
    return []

  # Period-lock flags (informational; linking mutates no entry). A failed lookup fails CLOSED.
  period_ids = list(dict.fromkeys(str(v["entry"]["fiscal_period_id"]) for v in by_entry.values()))
  try:
    async with session.begin_nested():
      periods = (
        (await session.execute(text("SELECT id, is_closed, locked_at FROM fiscal_periods WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": period_ids}))
        .mappings()
        .all()
      )
    locked_periods = {str(p["id"]) for p in periods if p["is_closed"] or p["locked_at"] is not None}
  except DBAPIError as e:
    log.warning(
      "fiscal period lock state unavailable, flagging candidates as locked", companyId=str(company_id), supplierInvoiceId=invoice_id, reason=pg_error_message(e)
    )
    locked_periods = set(period_ids)

  candidates: list[SupplierVoucherCandidate] = []
  for value in by_entry.values():
    entry, ap_debit_total, line_currency = value["entry"], value["total"], value["line_currency"]
    scored = _score_candidate(entry, ap_debit_total, line_currency, invoice, remaining_amount)
    if scored is None:
      continue
    candidates.append(
      {
        "journal_entry_id": str(entry["id"]),
        "voucher_series": entry.get("voucher_series"),
        "voucher_number": entry.get("voucher_number"),
        "entry_date": _iso(entry["entry_date"]),
        "description": entry.get("description"),
        "ap_debit_amount": round2(ap_debit_total),
        "settlement_side": settlement.side,
        "currency": invoice.get("currency"),
        "ap_line_currency": line_currency,
        "period_locked": str(entry["fiscal_period_id"]) in locked_periods,
        "confidence": scored[0],
        "match_reason": scored[1],
      }
    )

  # Confidence descending, then entry_date ascending (Array.prototype.sort is stable).
  candidates.sort(key=lambda c: (-c["confidence"], c["entry_date"]))
  return candidates[:limit]


def _score_candidate(
  entry: Mapping[str, Any], ap_debit_total: float, line_currency: str | None, invoice: Mapping[str, Any], remaining_amount: float
) -> tuple[float, str] | None:
  currency = invoice.get("currency")
  total = _num(invoice.get("total"))
  # A reference earns 0.99 only with an amount that settles the invoice; the ankomstnummer (Accounted's own 1, 2, 3
  # sequence) only ever counts with that corroboration.
  invoice_number_hit = description_mentions_reference(entry.get("description"), invoice.get("supplier_invoice_number"))
  arrival_hit = description_mentions_reference(entry.get("description"), invoice.get("arrival_number"))
  settles_invoice = amounts_match_exact(ap_debit_total, remaining_amount) or amounts_match_exact(ap_debit_total, total)
  if invoice_number_hit and settles_invoice:
    return (
      CONFIDENCE.OCR_REFERENCE_MATCH,
      f"Fakturanummer {invoice.get('supplier_invoice_number')} omnämnt i verifikatets beskrivning och beloppet stämmer",
    )
  if arrival_hit and settles_invoice:
    return CONFIDENCE.OCR_REFERENCE_MATCH, f"Ankomstnummer {invoice.get('arrival_number')} omnämnt i verifikatets beskrivning och beloppet stämmer"
  if invoice_number_hit:
    number, amount = invoice.get("supplier_invoice_number"), format_amount(ap_debit_total)
    reason = f"Fakturanummer {number} omnämnt i verifikatets beskrivning, men beloppet ({amount} {currency}) avviker från fakturans"
    return CONFIDENCE.REFERENCE_AMOUNT_MISMATCH, reason

  # Label guard: a settlement line stamped with another document's currency belongs to another supplier invoice.
  if (line_currency if line_currency is not None else currency) != currency:
    return None

  exact_remaining = amounts_match_exact(ap_debit_total, remaining_amount)
  exact_total = not exact_remaining and amounts_match_exact(ap_debit_total, total)
  fuzzy_remaining = not exact_remaining and not exact_total and amounts_match_fuzzy(ap_debit_total, remaining_amount)
  supplier = invoice.get("supplier")
  supplier_match = customer_name_matches(supplier.get("name") if isinstance(supplier, Mapping) else None, entry.get("description") or "", None)

  if exact_remaining and supplier_match:
    confidence, reason = CONFIDENCE.EXACT_AMOUNT_CUSTOMER, f"Exakt belopp ({format_amount(ap_debit_total)} {currency}) och leverantörsnamn matchar"
  elif exact_remaining:
    confidence, reason = CONFIDENCE.EXACT_AMOUNT_ONLY, f"Exakt belopp ({format_amount(ap_debit_total)} {currency})"
  elif exact_total and supplier_match:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, "Fakturans totalbelopp och leverantörsnamn matchar"
  elif exact_total:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_ONLY + 0.05, "Fakturans totalbelopp matchar"
  elif fuzzy_remaining and supplier_match:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, "Belopp nära (±1%) och leverantörsnamn matchar"
  elif fuzzy_remaining:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_ONLY, "Belopp nära (±1%)"
  else:
    return None

  if is_date_within_days(_iso(entry["entry_date"]), invoice.get("due_date") and _iso(invoice["due_date"]), 7):
    confidence = min(CONFIDENCE.OCR_REFERENCE_MATCH - 0.001, confidence + DATE_PROXIMITY_BUMP)
  return confidence, reason


type SupplierVoucherLinkErrorCode = Literal[
  "LINK_SI_VOUCHER_INVOICE_NOT_FOUND",
  "LINK_SI_VOUCHER_VOUCHER_NOT_FOUND",
  "LINK_SI_VOUCHER_NOT_POSTED",
  "LINK_SI_VOUCHER_NO_AP_DEBIT",
  "LINK_SI_VOUCHER_NO_BANK_CREDIT",
  "LINK_SI_VOUCHER_FULLY_ALLOCATED",
  "LINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED",
  "LINK_SI_VOUCHER_ALREADY_LINKED",
  "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING",
  "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
  "LINK_SI_VOUCHER_INVOICE_FULLY_PAID",
  "LINK_SI_VOUCHER_DB_ERROR",
]


@dataclass(slots=True)
class ValidateSupplierVoucherResult:
  """`ok` True carries what the voucher settles (`ap_debit_amount`, on either side: see SupplierVoucherCandidate),
  the side it was read from, the settlement line's currency, the voucher and the payment math; False carries `code`
  and `details`."""

  ok: bool
  code: SupplierVoucherLinkErrorCode | None = None
  details: dict[str, Any] | None = None
  ap_debit_amount: float = 0.0
  settlement_side: SupplierSettlementSideName | None = None
  ap_line_currency: str | None = None
  voucher: Mapping[str, Any] | None = None
  remaining_after: float = 0.0
  is_fully_paid: bool = False
  payment_amount: float = 0.0


async def validate_voucher_for_supplier_invoice_link(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], journal_entry_id: str
) -> ValidateSupplierVoucherResult:
  """Whether a journal entry can be linked as payment for a supplier invoice, with the RPC's guards in the RPC's order,
  so a staged link (MCP) is judged before approval the way the commit will judge it. The RPC stays the authority: the
  posted kontantmetod cut-off (LINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED) is not mirrored here and surfaces at commit."""
  remaining_amount = compute_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return ValidateSupplierVoucherResult(ok=False, code="LINK_SI_VOUCHER_INVOICE_FULLY_PAID")

  try:
    async with session.begin_nested():
      voucher = (
        (
          await session.execute(
            text("""
              SELECT id::text AS id, voucher_series, voucher_number, entry_date, description, status, source_type, fiscal_period_id::text AS fiscal_period_id,
                     company_id::text AS company_id
                FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": journal_entry_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    voucher = None
  if voucher is None:
    return ValidateSupplierVoucherResult(ok=False, code="LINK_SI_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return ValidateSupplierVoucherResult(ok=False, code="LINK_SI_VOUCHER_NOT_POSTED", details={"status": voucher["status"]})

  settlement = await resolve_supplier_settlement_side(session, company_id, invoice["id"])
  on_bank_credit = settlement.side == "bank_credit"
  no_side_code: SupplierVoucherLinkErrorCode = "LINK_SI_VOUCHER_NO_BANK_CREDIT" if on_bank_credit else "LINK_SI_VOUCHER_NO_AP_DEBIT"

  if (voucher["source_type"] or "") in EXCLUDED_SOURCE_TYPES:
    return ValidateSupplierVoucherResult(ok=False, code=no_side_code, details={"source_type": voucher["source_type"]})

  # amount_in_currency is the ONLY column quoted in a foreign invoice's currency: without it every FX line would be
  # unconvertible and this guard would reject vouchers it should accept.
  try:
    async with session.begin_nested():
      lines = (
        (
          await session.execute(
            text(
              "SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines"
              + " WHERE journal_entry_id = CAST(:id AS uuid)"
            ),
            {"id": journal_entry_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    lines = []
  if not lines:
    return ValidateSupplierVoucherResult(ok=False, code=no_side_code)

  # The label guard below still compares the RAW invoice currency, so a NULL row is rejected exactly as before.
  invoice_currency = document_currency(invoice.get("currency"))
  ap_debit_total = 0.0
  line_currency: str | None = None
  # A settlement-side line with no amount in the invoice's currency fails CLOSED, unless the whole matched side is
  # genuinely SEK-booked (the RPC's SEK-booked settlement gate). Counted per LINE, as the RPC does.
  unconvertible: tuple[str | None] | None = None
  readable_count = 0
  sek_side_total = 0.0
  foreign_label_count = 0
  for line in lines:
    if not (line["account_number"] or "").startswith(settlement.account_prefix):
      continue
    raw_side = _num(line["credit_amount"] if settlement.entry_side == "credit" else line["debit_amount"])
    if invoice_currency != "SEK" and raw_side > 0:
      if line["currency"] == invoice_currency and line["amount_in_currency"] is not None:
        readable_count += 1
      elif (line["currency"] or "SEK") == "SEK":
        sek_side_total += raw_side
      else:
        foreign_label_count += 1
    side_amount = ledger_line_side_amount_in(line, invoice_currency, settlement.entry_side)
    if side_amount is None:
      if raw_side > 0 and unconvertible is None:
        unconvertible = (line["currency"],)
      continue
    if side_amount <= 0:
      continue
    ap_debit_total += float(side_amount)
    if not line_currency:
      line_currency = line["currency"]
  ap_debit_total = round2(ap_debit_total)

  if unconvertible is not None:
    # SEK-booked settlement fallback, mirroring the RPC gate: zero readable lines, every unreadable line SEK-booked, a
    # sane exchange_rate, and the voucher's SEK total within 10% of remaining * rate. The RPC settles the FULL
    # remaining; the validation outcome only has to agree.
    exchange_rate = to_double(invoice["exchange_rate"]) if invoice.get("exchange_rate") is not None else 0.0
    fallback_eligible = readable_count == 0 and foreign_label_count == 0 and sek_side_total > 0 and 0 < exchange_rate < 100000
    if not fallback_eligible:
      return ValidateSupplierVoucherResult(
        ok=False, code="LINK_SI_VOUCHER_CURRENCY_MISMATCH", details={"invoice_currency": invoice.get("currency"), "line_currency": unconvertible[0]}
      )
    sek_total = round2(sek_side_total)
    booked_sek = round2(remaining_amount * exchange_rate)
    if abs(sek_total - booked_sek) > booked_sek * 0.1:
      return ValidateSupplierVoucherResult(
        ok=False,
        code="LINK_SI_VOUCHER_CURRENCY_MISMATCH",
        details={
          "invoice_currency": invoice.get("currency"),
          "line_currency": unconvertible[0],
          "reason": "fx_deviation_too_large",
          "expected_sek": booked_sek,
          "voucher_sek": sek_total,
        },
      )
    # Full-remaining settlement, exactly as the RPC computes it (line_currency is None here, no readable line).
    ap_debit_total = round2(remaining_amount)
  sek_fallback = unconvertible is not None

  if ap_debit_total <= 0:
    return ValidateSupplierVoucherResult(ok=False, code=no_side_code)

  # Label guard: a counterparty discriminator, not a unit check (see _score_candidate).
  effective = line_currency if line_currency is not None else invoice.get("currency")
  if effective != invoice.get("currency"):
    return ValidateSupplierVoucherResult(
      ok=False, code="LINK_SI_VOUCHER_CURRENCY_MISMATCH", details={"invoice_currency": invoice.get("currency"), "line_currency": effective}
    )

  if on_bank_credit:
    # Capacity of the 19xx credit, as in the RPC: rows for OTHER invoices have used part of it; this invoice's own row
    # is the already-linked guard's.
    invoice_id = str(invoice["id"])
    rows = [r for r in await _voucher_payment_rows(session, company_id, [journal_entry_id]) if r["supplier_invoice_id"] != invoice_id]
    if sek_fallback and rows:
      return ValidateSupplierVoucherResult(ok=False, code="LINK_SI_VOUCHER_FULLY_ALLOCATED", details={"linked_rows": len(rows)})
    if any(("SEK" if r["currency"] is None else r["currency"]) != invoice_currency for r in rows):
      return ValidateSupplierVoucherResult(
        ok=False, code="LINK_SI_VOUCHER_CURRENCY_MISMATCH", details={"invoice_currency": invoice.get("currency"), "reason": "voucher_settles_other_currency"}
      )
    used = round2(sum((_num(r["amount"]) for r in rows), 0.0))
    if ap_debit_total - used <= AMOUNT_TOLERANCE:
      return ValidateSupplierVoucherResult(ok=False, code="LINK_SI_VOUCHER_FULLY_ALLOCATED", details={"bank_credit": ap_debit_total, "already_linked": used})
    ap_debit_total = round2(ap_debit_total - used)

  if ap_debit_total > remaining_amount + AMOUNT_TOLERANCE:
    amount_key = "bank_credit" if on_bank_credit else "ap_debit"
    return ValidateSupplierVoucherResult(
      ok=False, code="LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", details={amount_key: ap_debit_total, "remaining": round2(remaining_amount)}
    )

  try:
    async with session.begin_nested():
      existing = (
        await session.execute(
          text("""
            SELECT id FROM supplier_invoice_payments
             WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:si AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1
          """),
          {"c": str(company_id), "si": str(invoice["id"]), "je": journal_entry_id},
        )
      ).first()
  except DBAPIError:
    existing = None
  if existing is not None:
    return ValidateSupplierVoucherResult(ok=False, code="LINK_SI_VOUCHER_ALREADY_LINKED")

  payment_amount = min(ap_debit_total, round2(remaining_amount))
  remaining_after = max(0, round2(remaining_amount - payment_amount))
  return ValidateSupplierVoucherResult(
    ok=True,
    ap_debit_amount=ap_debit_total,
    settlement_side=settlement.side,
    ap_line_currency=line_currency,
    voucher=dict(voucher),
    remaining_after=remaining_after,
    is_fully_paid=remaining_after <= AMOUNT_TOLERANCE,
    payment_amount=payment_amount,
  )


async def link_supplier_invoice_to_voucher(
  session: AsyncSession,
  user_id: Any,
  company_id: Any,
  *,
  supplier_invoice_id: str,
  journal_entry_id: str,
  notes: str | None = None,
  registration_in_ledger: bool = False,
  link_basis: ScopeFreeLinkBasis | None = None,
) -> LinkOutcome:
  """Atomically link an existing posted verifikat as payment for a supplier invoice (purchasing's
  link_supplier_invoice_to_voucher RPC), then emit supplier_invoice.paid when the link settled it in full, anchor the
  retained document, auto-reconcile the bank row and retire stale suggestions. `result` carries paymentId,
  invoiceStatus, paidAmount, remainingAmount, paymentAmount, journalEntryId and reconciledTransactionId.

  `registration_in_ledger` says the invoice's registration is already in the imported journal, so the link never books
  it first; the registration-first step it switches off comes with invoicing.delta.17."""
  basis = {"link_basis": link_basis} if link_basis is not None else {}
  try:
    async with session.begin_nested():
      result = await supplier_invoices_service.link_supplier_invoice_to_voucher(
        session, supplier_invoice_id, journal_entry_id, user_id, company_id, notes, **basis
      )
  except DBAPIError as e:
    message = pg_error_message(e)
    log.error(
      "link_supplier_invoice_to_voucher RPC error",
      companyId=str(company_id),
      userId=str(user_id),
      supplierInvoiceId=supplier_invoice_id,
      journalEntryId=journal_entry_id,
      message=message,
    )
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_DB_ERROR", details={"reason": message})

  if not result:
    return LinkOutcome(ok=False, code="LINK_SI_VOUCHER_DB_ERROR", details={"reason": "empty RPC response"})
  if not result.get("ok"):
    return LinkOutcome(ok=False, code=result.get("code"), details=result.get("details"))

  # The now-updated invoice for the supplier_invoice.paid payload (the full row, as the event type wants it).
  try:
    async with session.begin_nested():
      invoice = (
        (
          await session.execute(
            text("SELECT * FROM supplier_invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"i": supplier_invoice_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    invoice = None
  if invoice is not None:
    await emit_supplier_invoice_paid_if_settled(
      session,
      {
        "newStatus": result["invoice_status"],
        "supplierInvoice": dict(invoice),
        "paymentAmount": result["payment_amount"],
        "userId": str(user_id),
        "companyId": str(company_id),
      },
    )

  await anchor_supplier_invoice_document(session, company_id, supplier_invoice_id)

  reconciled_transaction_id: str | None = None
  try:
    recon = await auto_reconcile_transaction_for_linked_voucher(session, company_id, user_id, journal_entry_id, supplier_invoice_id=supplier_invoice_id)
    reconciled_transaction_id = (recon or {}).get("linkedTransactionId")
  except Exception as err:
    log.warning(
      "auto-reconcile of bank transaction after supplier voucher link failed (non-blocking)",
      companyId=str(company_id),
      supplierInvoiceId=supplier_invoice_id,
      journalEntryId=journal_entry_id,
      reason=str(err),
    )

  if result["invoice_status"] == "paid":
    await clear_settled_invoice_suggestions(session, company_id, "supplier_invoice", supplier_invoice_id)

  return LinkOutcome(
    ok=True,
    result={
      "paymentId": result["payment_id"],
      "invoiceStatus": result["invoice_status"],
      "paidAmount": result["paid_amount"],
      "remainingAmount": result["remaining_amount"],
      "paymentAmount": result["payment_amount"],
      "journalEntryId": result.get("journal_entry_id"),
      "reconciledTransactionId": reconciled_transaction_id,
    },
  )
