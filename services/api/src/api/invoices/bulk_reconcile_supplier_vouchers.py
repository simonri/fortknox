"""src/lib/invoices/bulk-reconcile-supplier-vouchers.ts: link open supplier invoices to already-posted GL payment
vouchers.

When a company is migrated (Fortnox via the migration providers), the GL arrives via SIE with the bank-payment vouchers
that settle accounts payable (Dr 2440 / Cr 1930), while the supplier invoices arrive as standalone rows with no link
to them: an invoice paid in the source GL shows as open and, past its due date, overdue. This pass links each open
payable to its matching posted voucher through the same matcher and link as the manual "Markera som betald ->
Befintlig verifikation" flow. It never creates, edits or deletes a journal entry: it only records a payment row
pointing at the existing voucher and advances the invoice.

Auto-linking is conservative: only an unambiguous match is linked unattended; everything else is surfaced for
review. Idempotent and order-independent.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import ScopeFreeLinkBasis
from api.invoices import supplier_voucher_matching
from api.invoices.duplicate_payment_guard import counterparty_search_terms
from api.invoices.invoice_matching import CONFIDENCE
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.invoices.supplier_voucher_matching import SupplierVoucherCandidate
from api.money import js_math_round, js_round2, to_double

log = structlog.get_logger("bulk-reconcile-supplier-vouchers")

# Minimum confidence for an UNATTENDED auto-link: a reference hit whose amount settles the invoice (0.99) or
# exact-remaining-amount AND supplier-name corroboration (0.95, the whole name: voucher_names_supplier). Reference with
# another amount (0.90) and amount-only matches (0.80, 0.85 with the date bump) are excluded.
AUTO_LINK_MIN_CONFIDENCE = 0.95
# Required confidence gap between the top candidate and the runner-up; a margin absorbs the +-0.05 date bump.
AUTO_LINK_MIN_MARGIN = 0.1
# 0.5 öre: the tolerance used across the matching/RPC paths.
AMOUNT_TOLERANCE = Decimal("0.005")
DEFAULT_MAX_INVOICES = 2000

# What separates words, on both sides of voucher_names_supplier.
_WORD_SEPARATORS = re.compile("[^A-Za-z0-9\\u00c0-\\u024f]+")
# The number a Fortnox payment voucher cites last in its text: "Levbet Leverantör AB (487)".
_CITED_INVOICE_NUMBER = re.compile(r"\(([0-9]+)\)\s*\Z")

type ReconcileReviewReason = Literal[
  "multiple_candidates",
  "low_confidence",
  "amount_exceeds_remaining",
  "voucher_contested",
  "paid_before_invoice",
  "names_other_invoice",
]


class ReconcileLink(TypedDict):
  supplier_invoice_id: str
  supplier_invoice_number: str | None
  journal_entry_id: str
  payment_amount: Any
  invoice_status: Literal["paid", "partially_paid"]
  confidence: float
  match_reason: str
  link_basis: ScopeFreeLinkBasis
  """The rule that chose the pair. A dry run's plan carries it to the provider migration's settle phase."""


class ReconcileReviewItem(TypedDict):
  supplier_invoice_id: str
  supplier_invoice_number: str | None
  reason: ReconcileReviewReason
  candidates: list[SupplierVoucherCandidate]


class ReconcileResult(TypedDict):
  scanned: int
  """Open payables considered (after credit-note / zero-remaining filtering)."""
  autoLinked: int
  ambiguous: int
  unmatched: int
  capped: bool
  """True when more payables existed than max_invoices and the rest were skipped."""
  links: list[ReconcileLink]
  review: list[ReconcileReviewItem]


def _auto_link_basis(confidence: float) -> ScopeFreeLinkBasis:
  """The rule that cleared AUTO_LINK_MIN_CONFIDENCE. Only a reference hit reaches OCR_REFERENCE_MATCH (the date bump
  stops below it); what else clears the bar is the exact amount with the supplier's name."""
  return "rule_ocr_reference" if confidence >= CONFIDENCE.OCR_REFERENCE_MATCH else "rule_counterparty"


def voucher_names_supplier(supplier_name: str | None, description: str | None) -> bool:
  """Whether the voucher text names the supplier in full: every distinctive word of its name stands in the text as a
  word of its own. The scorer's corroboration is any one word of the name, which a town or trade word shared by
  unrelated suppliers also gives (crm#1648): fair for a person choosing, no reason to link with nobody looking."""
  if not supplier_name or not description:
    return False
  terms = counterparty_search_terms(_WORD_SEPARATORS.sub(" ", supplier_name))
  if not terms:
    return False
  words = set(_WORD_SEPARATORS.split(description.lower()))
  return all(term in words for term in terms)


def paid_before_invoice(candidate: Mapping[str, Any], invoice: Mapping[str, Any]) -> bool:
  """A voucher dated before the invoice cannot be its payment: the debt did not exist yet. A recurring supplier's
  payment last month scores as this invoice's exact amount and name (PH 241). An unattended link never takes one; a
  person still can, from the review list."""
  invoice_date = invoice.get("invoice_date")
  return bool(invoice_date) and candidate["entry_date"] < invoice_date


def cites_other_invoice(candidate: Mapping[str, Any], invoice: Mapping[str, Any]) -> bool:
  """Whether the voucher text cites another invoice than this one. Fortnox ends a payment voucher's text with its own
  number for the invoice it paid, which an imported invoice keeps as fortnox_number (PH 264). No number on either
  side decides nothing."""
  own = (invoice.get("fortnox_number") or "").strip()
  if not own:
    return False
  cited = _CITED_INVOICE_NUMBER.search(candidate.get("description") or "")
  return cited is not None and cited.group(1) != own


def _dec(value: Any) -> Decimal:
  return value if isinstance(value, Decimal) else Decimal(str(value))


def _remaining_of(inv: dict[str, Any]) -> Decimal:
  """The outstanding balance in the INVOICE's currency; every comparison pairs it with the candidate's
  ap_debit_amount, which the matcher also quotes in the invoice's currency."""
  if inv.get("remaining_amount") is not None:
    return max(Decimal(0), _dec(inv["remaining_amount"]))
  return max(Decimal(0), js_round2(to_double(inv["total"]) - to_double(inv.get("paid_amount") or 0)))


async def _open_payables(session: AsyncSession, company_id: Any, invoice_ids: Sequence[str] | None) -> list[dict[str, Any]]:
  scope = " AND si.id = ANY(CAST(:ids AS uuid[]))" if invoice_ids is not None else ""
  rows = await session.execute(
    text(f"""
      SELECT si.id::text AS id, si.supplier_invoice_number, si.fortnox_number, si.arrival_number, si.status, si.currency, si.total, si.paid_amount,
             si.remaining_amount, si.invoice_date::text AS invoice_date,
             si.due_date::text AS due_date, si.paid_at, si.exchange_rate, si.supplier_id::text AS supplier_id,
             si.is_credit_note, CASE WHEN s.id IS NULL THEN NULL ELSE jsonb_build_object('id', s.id, 'name', s.name) END AS supplier
      FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
      WHERE si.company_id = CAST(:c AS uuid) AND si.status = ANY(CAST(:statuses AS text[])){scope}
      ORDER BY si.due_date ASC, si.id ASC
    """),
    {"c": str(company_id), "statuses": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES), "ids": list(invoice_ids) if invoice_ids is not None else None},
  )
  return [dict(r) for r in rows.mappings()]


async def _voucher_consumed(session: AsyncSession, company_id: Any, journal_entry_id: str) -> bool:
  found = await session.execute(
    text("SELECT 1 FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1"),
    {"c": str(company_id), "je": journal_entry_id},
  )
  return found.first() is not None


async def reconcile_supplier_invoice_vouchers(
  session: AsyncSession,
  *,
  company_id: Any,
  user_id: Any,
  dry_run: bool = False,
  max_invoices: int | None = None,
  invoice_ids: Sequence[str] | None = None,
  on_progress: Callable[[int, int], None] | None = None,
) -> ReconcileResult:
  """Link open supplier-invoice payables to their matching already-posted GL vouchers. `user_id` is written onto the
  supplier_invoice_payments row and the emitted event; `invoice_ids` scopes a durable import's current batch (omitted
  = the maintenance scan of every open payable)."""
  cap = max_invoices if max_invoices is not None else DEFAULT_MAX_INVOICES
  result: ReconcileResult = {"scanned": 0, "autoLinked": 0, "ambiguous": 0, "unmatched": 0, "capped": False, "links": [], "review": []}

  # 1. Open payables with an outstanding balance, credit notes excluded, in a deterministic order.
  invoices = await _open_payables(session, company_id, invoice_ids)
  payables = [inv for inv in invoices if not inv.get("is_credit_note") and _remaining_of(inv) > AMOUNT_TOLERANCE]
  to_process = payables[:cap]
  if len(payables) > cap:
    result["capped"] = True
    log.warning("reconcile capped to maxInvoices: remaining payables left for a later run", companyId=str(company_id), totalPayables=len(payables), cap=cap)

  # 2. Every voucher already consumed as a supplier payment: the matcher and the link let one voucher pay several
  #    invoices up to what it holds; an UNATTENDED link never shares one, so exclusivity is enforced here.
  consumed: set[str] = set()
  if invoice_ids is None:
    rows = await session.execute(
      text("SELECT journal_entry_id::text FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NOT NULL"),
      {"c": str(company_id)},
    )
    consumed = {je for je in rows.scalars() if je}

  # 3. Per-invoice candidate gathering (read-only); decide auto-eligibility.
  auto_plans: list[dict[str, Any]] = []
  for invoice in to_process:
    result["scanned"] += 1
    candidates = await supplier_voucher_matching.find_matching_vouchers_for_supplier_invoice(session, company_id, invoice, limit=5)
    if invoice_ids is not None:
      # A durable batch must not scan every historical payment: check only its proposed vouchers.
      for candidate in candidates:
        if await _voucher_consumed(session, company_id, candidate["journal_entry_id"]):
          consumed.add(candidate["journal_entry_id"])
    fresh = [c for c in candidates if c["journal_entry_id"] not in consumed]
    if not fresh:
      result["unmatched"] += 1
      continue

    # Only a voucher dated on or after the invoice can be its payment, and not one that cites another invoice's number.
    datable = [c for c in fresh if not paid_before_invoice(c, invoice)]
    citing = [c for c in datable if not cites_other_invoice(c, invoice)]
    if not citing:
      result["ambiguous"] += 1
      result["review"].append(_review(invoice, "names_other_invoice" if datable else "paid_before_invoice", fresh))
      continue

    top = citing[0]
    runner_up = citing[1] if len(citing) > 1 else None
    remaining = _remaining_of(invoice)
    # Below a reference hit, what cleared the bar is the exact amount with the supplier's name: the whole name.
    confident_enough = top["confidence"] >= AUTO_LINK_MIN_CONFIDENCE and (
      top["confidence"] >= CONFIDENCE.OCR_REFERENCE_MATCH or voucher_names_supplier((invoice.get("supplier") or {}).get("name"), top["description"])
    )
    clear_margin = runner_up is None or top["confidence"] - runner_up["confidence"] >= AUTO_LINK_MIN_MARGIN
    # The link refuses a voucher whose AP debit exceeds the remaining amount (both in the invoice's currency).
    amount_fits = _dec(top["ap_debit_amount"]) <= remaining + AMOUNT_TOLERANCE

    if confident_enough and clear_margin and amount_fits:
      auto_plans.append({"invoice": invoice, "candidates": fresh, "top": top})
    else:
      result["ambiguous"] += 1
      reason: ReconcileReviewReason = "low_confidence" if not confident_enough else "amount_exceeds_remaining" if not amount_fits else "multiple_candidates"
      result["review"].append(_review(invoice, reason, fresh))

  # 4. Cross-invoice uniqueness: a voucher that is the top pick for more than one invoice links NONE of them.
  claims: dict[str, list[dict[str, Any]]] = {}
  for plan in auto_plans:
    claims.setdefault(plan["top"]["journal_entry_id"], []).append(plan)
  safe_plans: list[dict[str, Any]] = []
  for claimants in claims.values():
    if len(claimants) == 1:
      safe_plans.append(claimants[0])
      continue
    for c in claimants:
      result["ambiguous"] += 1
      result["review"].append(_contested(c))

  # 5. Link the unambiguous plans in a deterministic order (a missing due date first, as `?? ''` sorted it).
  safe_plans.sort(key=lambda p: (p["invoice"].get("due_date") or "", p["invoice"]["id"]))

  done = 0
  for plan in safe_plans:
    top = plan["top"]
    remaining = _remaining_of(plan["invoice"])

    # Defensive: a voucher consumed earlier in THIS batch is off-limits.
    if top["journal_entry_id"] in consumed:
      result["ambiguous"] += 1
      result["review"].append(_contested(plan))
      continue

    link_basis = _auto_link_basis(top["confidence"])

    if dry_run:
      debit = _dec(top["ap_debit_amount"])
      result["autoLinked"] += 1
      result["links"].append(
        {
          "supplier_invoice_id": plan["invoice"]["id"],
          "supplier_invoice_number": plan["invoice"].get("supplier_invoice_number"),
          "journal_entry_id": top["journal_entry_id"],
          "payment_amount": min(debit, remaining),
          "invoice_status": "paid" if debit >= remaining - AMOUNT_TOLERANCE else "partially_paid",
          "confidence": top["confidence"],
          "match_reason": top["match_reason"],
          "link_basis": link_basis,
        }
      )
      consumed.add(top["journal_entry_id"])
      done += 1
      if on_progress:
        on_progress(done, len(safe_plans))
      continue

    outcome = await supplier_voucher_matching.link_supplier_invoice_to_voucher(
      session,
      user_id,
      company_id,
      supplier_invoice_id=plan["invoice"]["id"],
      journal_entry_id=top["journal_entry_id"],
      notes=f"Auto-länkad vid avstämning ({int(js_math_round(top['confidence'] * 100))}% säkerhet): {top['match_reason']}",
      # A migrated invoice's registration came in with the SIE journal: never book it again.
      registration_in_ledger=True,
      link_basis=link_basis,
    )
    if outcome.ok and outcome.result is not None:
      result["autoLinked"] += 1
      consumed.add(top["journal_entry_id"])
      result["links"].append(
        {
          "supplier_invoice_id": plan["invoice"]["id"],
          "supplier_invoice_number": plan["invoice"].get("supplier_invoice_number"),
          "journal_entry_id": top["journal_entry_id"],
          "payment_amount": outcome.result["paymentAmount"],
          "invoice_status": outcome.result["invoiceStatus"],
          "confidence": top["confidence"],
          "match_reason": top["match_reason"],
          "link_basis": link_basis,
        }
      )
    else:
      # The link re-validates atomically; a rejection (race, already linked, amount drift) is not a clean auto-link.
      result["ambiguous"] += 1
      result["review"].append(_contested(plan))
      log.warning(
        "auto-link rejected by RPC",
        companyId=str(company_id),
        supplierInvoiceId=plan["invoice"]["id"],
        journalEntryId=top["journal_entry_id"],
        code=outcome.code,
      )

    done += 1
    if on_progress:
      on_progress(done, len(safe_plans))

  log.info(
    "reconcile complete",
    companyId=str(company_id),
    dryRun=dry_run,
    scanned=result["scanned"],
    autoLinked=result["autoLinked"],
    ambiguous=result["ambiguous"],
    unmatched=result["unmatched"],
    capped=result["capped"],
  )
  return result


def _review(invoice: Mapping[str, Any], reason: ReconcileReviewReason, candidates: list[SupplierVoucherCandidate]) -> ReconcileReviewItem:
  return {
    "supplier_invoice_id": invoice["id"],
    "supplier_invoice_number": invoice.get("supplier_invoice_number"),
    "reason": reason,
    "candidates": candidates,
  }


def _contested(plan: dict[str, Any]) -> ReconcileReviewItem:
  return _review(plan["invoice"], "voucher_contested", plan["candidates"])
