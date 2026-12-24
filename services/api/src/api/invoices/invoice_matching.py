"""src/lib/invoices/invoice-matching.ts: auto-match income bank rows to unpaid customer invoices.

The scoring helpers (CONFIDENCE, amountsMatchExact, amountsMatchFuzzy, customerNameMatches,
descriptionMentionsReference) were ported early by invoicing.api.01 for voucher-matching.ts; invoicing.api.06 adds
the matcher itself (calculateMatchScore, findInvoiceMatchCandidates, findMatchingInvoices, getBestInvoiceMatch).
banking.delta.18 split it, as f55bc8614 does, into the pool a batch reads once (load_invoice_match_pool) and the pure scoring of
one row against it (match_invoice_candidates, best_invoice_match); the scoring rules are still b0b481b9d's (invoicing.delta.15).

Amounts are the doubles PostgREST handed the TS; the comparisons run on floats as the TS did. Invoice rows are the
PostgREST JSON shape (pg_row), with the `customer` and `credit_notes` embeds.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.js_error import js_str
from api.common.js_regex import js_re
from api.invoices.duplicate_guard_currency import invoice_amount_sek, normalize_currency_code
from api.invoices.duplicate_payment_guard import normalize_ocr_reference
from api.invoices.ocr_keys import distinctive_reference_keys, matches_normalized_reference
from api.money import js_math_round, to_double


class CONFIDENCE:
  """Confidence thresholds, shared by transaction -> invoice and existing-verifikat -> invoice matching."""

  OCR_REFERENCE_MATCH = 0.99
  # A reference key inside the free bank text rather than the reference field.
  OCR_REFERENCE_IN_TEXT = 0.85
  # Voucher matching: the invoice number sits in the verifikat text but the amount does not settle the invoice.
  REFERENCE_AMOUNT_MISMATCH = 0.9
  EXACT_AMOUNT_CUSTOMER = 0.95
  EXACT_AMOUNT_ONLY = 0.80
  FUZZY_AMOUNT_CUSTOMER = 0.70
  FUZZY_AMOUNT_ONLY = 0.50
  MIN_THRESHOLD = 0.50


# ±1% for FX fees.
_FUZZY_TOLERANCE = 0.01


def amounts_match_exact(transaction_amount: Any, invoice_total: Any) -> bool:
  """Both rounded to two decimals (`Math.round(x * 100) / 100`) and compared."""
  tx = js_math_round(to_double(transaction_amount) * 100) / 100
  inv = js_math_round(to_double(invoice_total) * 100) / 100
  return tx == inv


def amounts_match_fuzzy(transaction_amount: Any, invoice_total: Any) -> bool:
  """Within ±1%, the tolerance capped at 500 SEK to prevent false positives on large invoices."""
  total = to_double(invoice_total)
  if total == 0:
    return False
  diff = abs(to_double(transaction_amount) - total)
  tolerance = min(total * _FUZZY_TOLERANCE, 500)
  return diff <= tolerance


_WHITESPACE = js_re(r"\s+")


def customer_name_matches(customer_name: str | None, transaction_description: str, merchant_name: str | None) -> bool:
  """Whether any significant word (more than two characters) of the customer name appears in the transaction."""
  if not customer_name:
    return False
  search_terms = [term for term in _WHITESPACE.split(customer_name.lower()) if len(term) > 2]
  search_text = f"{transaction_description} {merchant_name or ''}".lower()
  return any(term in search_text for term in search_terms)


def _is_digit(ch: str) -> bool:
  return "0" <= ch <= "9"


def description_mentions_reference(description: str | None, reference: str | int | None) -> bool:
  """Whether `reference` appears in `description` as a whole number: whitespace is stripped from both sides first,
  then a hit may not touch a digit on either side (keeps ankomstnummer 14 out of "Levbet Tele2 (1814)")."""
  if not description or reference is None:
    return False
  haystack = _WHITESPACE.sub("", description).lower()
  needle = _WHITESPACE.sub("", str(reference)).lower()
  if len(needle) < 2:
    return False
  start = 0
  while start + len(needle) <= len(haystack):
    at = haystack.find(needle, start)
    if at == -1:
      return False
    before = haystack[at - 1] if at > 0 else ""
    after = haystack[at + len(needle)] if at + len(needle) < len(haystack) else ""
    if not _is_digit(before) and not _is_digit(after):
      return True
    start = at + 1
  return False


class InvoiceMatch(TypedDict):
  invoice: dict[str, Any]
  confidence: float
  matchReason: str


class InvoiceMatchExclusion(TypedDict):
  """An invoice dropped before scoring: `unconverted_fx` is a foreign-currency invoice with no stored SEK conversion
  compared against a SEK bank row (remedy: POST /invoices/{id}/refresh-exchange-rate)."""

  invoiceId: str
  invoiceNumber: str | None
  currency: str
  reason: Literal["unconverted_fx"]


class InvoiceMatchResult(TypedDict):
  matches: list[InvoiceMatch]
  unconvertedFxCount: int
  unconvertedFxInvoices: list[InvoiceMatchExclusion]


def _customer_name(invoice: Mapping[str, Any]) -> str | None:
  customer = invoice.get("customer")
  return customer.get("name") if isinstance(customer, Mapping) else None


def calculate_match_score(transaction: Mapping[str, Any], invoice: Mapping[str, Any]) -> dict[str, Any]:
  """calculateMatchScore: {confidence, matchReason} for one invoice against a bank row."""
  transaction_amount = transaction.get("amount")
  invoice_total = invoice.get("total")

  exact_amount = amounts_match_exact(transaction_amount, invoice_total)
  fuzzy_amount = not exact_amount and amounts_match_fuzzy(transaction_amount, invoice_total)
  customer_match = customer_name_matches(_customer_name(invoice), js_str(transaction.get("description")), transaction.get("merchant_name"))
  amount_label = f"{js_str(invoice_total)} {js_str(invoice.get('currency'))}"

  if exact_amount and customer_match:
    return {"confidence": CONFIDENCE.EXACT_AMOUNT_CUSTOMER, "matchReason": f"Exakt belopp ({amount_label}) och kundnamn matchar"}
  if exact_amount:
    return {"confidence": CONFIDENCE.EXACT_AMOUNT_ONLY, "matchReason": f"Exakt belopp ({amount_label})"}
  if fuzzy_amount and customer_match:
    return {"confidence": CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, "matchReason": "Belopp nära (±1%) och kundnamn matchar"}
  if fuzzy_amount:
    return {"confidence": CONFIDENCE.FUZZY_AMOUNT_ONLY, "matchReason": "Belopp nära (±1%)"}
  return {"confidence": 0, "matchReason": ""}


def _remaining_or_total(invoice: Mapping[str, Any]) -> Any:
  remaining = invoice.get("remaining_amount")
  return remaining if remaining is not None else invoice.get("total")


def _comparable_amount(invoice: Mapping[str, Any], transaction: Mapping[str, Any], invoice_amount: Any) -> float | None:
  """The invoice's outstanding amount in the transaction's currency from STORED data, or None: never the raw foreign
  amount dressed up as kronor. Same currency compares raw magnitudes; cross-currency needs a SEK bank row and the
  invoice's stored SEK conversion (invoiceAmountSek)."""
  invoice_currency = normalize_currency_code(invoice.get("currency"))
  transaction_currency = normalize_currency_code(transaction.get("currency"))
  if invoice_currency == transaction_currency:
    return to_double(invoice_amount)
  if transaction_currency != "SEK":
    return None
  sek = invoice_amount_sek(invoice_amount, invoice_currency, invoice.get("total"), invoice.get("total_sek"), invoice.get("exchange_rate"))
  return None if sek is None else to_double(sek)


def _is_unconverted_foreign_invoice(invoice: Mapping[str, Any], transaction: Mapping[str, Any]) -> bool:
  """True when only the invoice's own missing SEK conversion keeps it out (what refresh-exchange-rate repairs)."""
  invoice_currency = normalize_currency_code(invoice.get("currency"))
  return (
    normalize_currency_code(transaction.get("currency")) == "SEK"
    and invoice_currency != "SEK"
    and invoice_amount_sek(_remaining_or_total(invoice), invoice_currency, invoice.get("total"), invoice.get("total_sek"), invoice.get("exchange_rate")) is None
  )


def _empty_result() -> InvoiceMatchResult:
  return {"matches": [], "unconvertedFxCount": 0, "unconvertedFxInvoices": []}


def _amount(value: Any) -> float:
  """`transaction.amount` as the TS compared it (a missing amount compares as 0 does)."""
  return 0.0 if value is None else to_double(value)


async def find_matching_invoices(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any]) -> list[InvoiceMatch]:
  """findMatchingInvoices: the candidates without the exclusion diagnostics."""
  return (await find_invoice_match_candidates(session, company_id, transaction))["matches"]


_CANDIDATES_SQL = text("""
  SELECT i.*,
         to_jsonb(c.*) AS customer,
         COALESCE(
           (SELECT jsonb_agg(jsonb_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete))
              FROM invoices cn WHERE cn.credited_invoice_id = i.id),
           '[]'::jsonb
         ) AS credit_notes
    FROM invoices i
    LEFT JOIN customers c ON c.id = i.customer_id
   WHERE i.company_id = CAST(:c AS uuid)
     AND i.document_type = 'invoice'
     AND i.credited_invoice_id IS NULL
     AND i.status IN ('sent', 'overdue', 'partially_paid')
   ORDER BY i.id
""")

_PAID_SQL = text("""
  SELECT id, invoice_id FROM invoice_payments
   WHERE company_id = CAST(:c AS uuid) AND invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL
   ORDER BY id
""")


async def load_invoice_match_pool(session: AsyncSession, company_id: Any) -> dict[str, Any]:
  """loadInvoiceMatchPool: the open, payable customer invoices of a company, {invoices: [...]} ordered by id, read once for a
  whole batch of bank rows. A failed invoice read is an empty pool; a failed payment-voucher read raises, because without it a
  status-leaked paid invoice would be offered again."""
  # Proformas, delivery notes and quotes are never receivables. One SELECT ordered by id, as the pages were; a failed
  # read answers no matches.
  try:
    async with session.begin_nested():
      invoices = [pg_row(r) for r in (await session.execute(_CANDIDATES_SQL, {"c": str(company_id)})).mappings().all()]
  except DBAPIError:
    return {"invoices": []}

  # Defensive filter: an invoice credited by a live credit note, or a sent/overdue invoice whose payment voucher
  # exists although the status leaked, would double-book the receipt. Partially paid invoices take more payments.
  payable_invoices = [
    invoice
    for invoice in invoices
    if not invoice.get("credited_invoice_id")
    and not any(cn.get("status") != "cancelled" and cn.get("creation_complete") is not False for cn in invoice.get("credit_notes") or [])
  ]
  full_candidate_ids = [str(inv["id"]) for inv in payable_invoices if inv.get("status") in ("sent", "overdue")]
  paid_ids: set[str] = set()
  if full_candidate_ids:
    # A refused read raises, as fetchAllRows threw; the savepoint keeps the caller's transaction usable.
    async with session.begin_nested():
      rows = (await session.execute(_PAID_SQL, {"c": str(company_id), "ids": full_candidate_ids})).all()
    paid_ids = {str(row.invoice_id) for row in rows}
  return {"invoices": [inv for inv in payable_invoices if str(inv["id"]) not in paid_ids]}


def match_invoice_candidates(transaction: Mapping[str, Any], pool: Mapping[str, Any]) -> InvoiceMatchResult:
  """matchInvoiceCandidates: score one income bank row against a loaded pool. The candidates sorted by confidence (ties prefer the
  invoice asking to be paid to the account the money landed on), plus the foreign-currency invoices withheld for a missing SEK
  conversion. Pure."""
  filtered_invoices = pool["invoices"]
  if _amount(transaction.get("amount")) <= 0 or not filtered_invoices:
    return _empty_result()

  matches: list[InvoiceMatch] = []
  unconverted_fx_invoices: list[InvoiceMatchExclusion] = []

  # OCR/Bankgiro reference (the bare invoice number or the printed OCR): highest confidence, short-circuits.
  normalized_ref = normalize_ocr_reference(transaction.get("reference"))
  if normalized_ref:
    for invoice in filtered_invoices:
      if matches_normalized_reference(invoice.get("invoice_number"), normalized_ref):
        matches.append(
          {
            "invoice": invoice,
            "confidence": CONFIDENCE.OCR_REFERENCE_MATCH,
            "matchReason": f"OCR-referens matchar fakturanummer {js_str(invoice.get('invoice_number'))}",
          }
        )
    if matches:
      return {"matches": matches, "unconvertedFxCount": 0, "unconvertedFxInvoices": []}

  # Fallback: the OCR inside the free bank text. Weaker, never short-circuits; each field is normalised on its own.
  reference_haystacks = [d for d in (normalize_ocr_reference(v) for v in (transaction.get("description"), transaction.get("merchant_name"))) if d]
  reference_in_text_ids: set[str] = set()
  if reference_haystacks:
    for invoice in filtered_invoices:
      keys = distinctive_reference_keys(invoice.get("invoice_number"))
      if any(key in digits for key in keys for digits in reference_haystacks):
        reference_in_text_ids.add(str(invoice["id"]))

  def in_text_match(invoice: dict[str, Any]) -> InvoiceMatch:
    return {
      "invoice": invoice,
      "confidence": CONFIDENCE.OCR_REFERENCE_IN_TEXT,
      "matchReason": f"OCR-referens för faktura {js_str(invoice.get('invoice_number'))} förekommer i banktexten",
    }

  transaction_amount = _amount(transaction.get("amount"))
  for invoice in filtered_invoices:
    reference_in_text = str(invoice["id"]) in reference_in_text_ids
    compare_amount = _comparable_amount(invoice, transaction, _remaining_or_total(invoice))
    if compare_amount is None:
      # A reference names the invoice on its own, so it survives the missing conversion.
      if reference_in_text:
        matches.append(in_text_match(invoice))
        continue
      if _is_unconverted_foreign_invoice(invoice, transaction):
        unconverted_fx_invoices.append(
          {"invoiceId": str(invoice["id"]), "invoiceNumber": invoice.get("invoice_number"), "currency": invoice.get("currency"), "reason": "unconverted_fx"}
        )
      continue

    amount_diff = abs(transaction_amount - compare_amount)
    tolerance = compare_amount * _FUZZY_TOLERANCE
    if amount_diff > tolerance and transaction_amount != compare_amount:
      # Amount off, reference present: still the invoice the payer named.
      if reference_in_text:
        matches.append(in_text_match(invoice))
      continue

    score = calculate_match_score(transaction, {**invoice, "total": compare_amount})
    confidence = score["confidence"]
    # Two readings of the same invoice: offered once, under the stronger reason.
    if reference_in_text and CONFIDENCE.OCR_REFERENCE_IN_TEXT > confidence:
      matches.append(in_text_match(invoice))
    elif confidence >= CONFIDENCE.MIN_THRESHOLD:
      matches.append({"invoice": invoice, "confidence": confidence, "matchReason": score["matchReason"]})

  landed_on = transaction.get("cash_account_id")

  def prefers(match: InvoiceMatch) -> int:
    return 1 if landed_on and str(match["invoice"].get("payment_cash_account_id")) == str(landed_on) else 0

  matches.sort(key=lambda m: (-m["confidence"], -prefers(m)))

  return {"matches": matches, "unconvertedFxCount": len(unconverted_fx_invoices), "unconvertedFxInvoices": unconverted_fx_invoices}


def best_invoice_match(transaction: Mapping[str, Any], pool: Mapping[str, Any], min_confidence: float = 0.80) -> InvoiceMatch | None:
  """bestInvoiceMatch: the highest-confidence match for one bank row when it reaches `min_confidence`, else None. Pure."""
  matches = match_invoice_candidates(transaction, pool)["matches"]
  return matches[0] if matches and matches[0]["confidence"] >= min_confidence else None


async def find_invoice_match_candidates(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any]) -> InvoiceMatchResult:
  """findInvoiceMatchCandidates: one row against its own read of the pool."""
  if _amount(transaction.get("amount")) <= 0:
    return _empty_result()
  return match_invoice_candidates(transaction, await load_invoice_match_pool(session, company_id))


async def get_best_invoice_match(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], min_confidence: float = 0.80) -> InvoiceMatch | None:
  """getBestInvoiceMatch: the highest-confidence candidate when it reaches `min_confidence`, else None."""
  matches = await find_matching_invoices(session, company_id, transaction)
  if matches and matches[0]["confidence"] >= min_confidence:
    return matches[0]
  return None
