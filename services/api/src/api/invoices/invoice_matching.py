"""src/lib/invoices/invoice-matching.ts: auto-match income bank rows to unpaid customer invoices.

Reading and scoring are separate: load_invoice_match_pool() reads the open invoices once for a batch of bank rows, and
the scorers are pure, so a batch never re-reads the same invoices for every row.

Amounts are the doubles PostgREST handed the TS; the comparisons run on floats as the TS did. Invoice rows are the
PostgREST JSON shape (pg_row), with the `customer` and `credit_notes` embeds.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import EXCLUDE_CREDIT_NOTES_SQL
from api.bookkeeping.rows import pg_row
from api.common.invariants.reference_number import description_mentions_reference as description_mentions_reference
from api.common.invariants.reference_number import normalize_ocr_reference
from api.common.js_error import js_str
from api.common.js_regex import js_re
from api.invoices.duplicate_guard_currency import invoice_amount_sek, normalize_currency_code
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES
from api.invoices.ocr_keys import InvoiceReferenceForm, distinctive_reference_keys, invoices_named_by_reference, invoices_named_in_tiers
from api.money import js_math_round, to_double
from api.transactions.invoice_document_refusal import invoice_document_refusal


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


# A Swedish mobile number standing in free text as a whole token: +46 7x, 0046 7x or 07x, then eight more digits, single
# spaces or hyphens allowed between digits; or 467 and eight digits written together, how SEB writes a Swish payer's
# number (crm#1399). The token may not touch a digit on either side, so a 16-digit Swish id never reads as a number.
_SWEDISH_MOBILE_IN_TEXT = js_re(r"(?<![\d+])(?:(?:(?:\+|00)46[ -]?|0)(7(?:[ -]?\d){8})|46(7\d{8}))(?!\d)")
_NON_DIGIT = js_re(r"\D")
_NOT_PHONE_CHAR = js_re(r"[^\d+]")
_BARE_COUNTRY_CODE_MOBILE = js_re(r"^467\d{8}$")
_SUBSCRIBER_NUMBER = js_re(r"^7\d{8}$")


def swedish_mobile_numbers_in(text_value: str | None) -> list[str]:
  """The Swedish mobile numbers in a bank text, normalised to `+467XXXXXXXX`."""
  if not text_value:
    return []
  return ["+46" + _NON_DIGIT.sub("", m[1] if m[1] is not None else m[2]) for m in _SWEDISH_MOBILE_IN_TEXT.finditer(text_value)]


def normalize_swedish_mobile(phone: str | None) -> str | None:
  """A stored phone number (customers.phone, any format) as `+467XXXXXXXX`, or None when it is not a Swedish mobile."""
  if not phone:
    return None
  digits = _NOT_PHONE_CHAR.sub("", phone)
  if digits.startswith("+46"):
    digits = digits[3:]
  elif digits.startswith("0046"):
    digits = digits[4:]
  elif _BARE_COUNTRY_CODE_MOBILE.search(digits):
    digits = digits[2:]
  digits = digits.removeprefix("0")
  return f"+46{digits}" if _SUBSCRIBER_NUMBER.search(digits) else None


def customer_phone_matches(customer_phone: str | None, transaction: Mapping[str, Any]) -> bool:
  """Whether the customer's mobile number appears in the bank row, each field searched on its own. Swish payments carry
  the payer's number in the bank text, often with no name at all: the same signal as a name match."""
  phone = normalize_swedish_mobile(customer_phone)
  if not phone:
    return False
  return any(phone in swedish_mobile_numbers_in(transaction.get(field)) for field in ("description", "merchant_name", "reference"))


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


class InvoiceMatchPool(TypedDict):
  """The open customer invoices a batch of bank rows is matched against, already narrowed to what may be offered: fakturor
  only, no credit note, no invoice a live credit note covers, no sent/overdue invoice whose payment voucher exists. By id."""

  invoices: Sequence[dict[str, Any]]


def _customer_field(invoice: Mapping[str, Any], field: str) -> str | None:
  customer = invoice.get("customer")
  return customer.get(field) if isinstance(customer, Mapping) else None


def calculate_match_score(transaction: Mapping[str, Any], invoice: Mapping[str, Any]) -> dict[str, Any]:
  """calculateMatchScore: {confidence, matchReason} for one invoice against a bank row."""
  transaction_amount = transaction.get("amount")
  invoice_total = invoice.get("total")

  exact_amount = amounts_match_exact(transaction_amount, invoice_total)
  fuzzy_amount = not exact_amount and amounts_match_fuzzy(transaction_amount, invoice_total)
  name_match = customer_name_matches(_customer_field(invoice, "name"), js_str(transaction.get("description")), transaction.get("merchant_name"))
  # A phone hit counts as the customer, like a name hit; the amount is still required. The name reason wins.
  phone_match = not name_match and customer_phone_matches(_customer_field(invoice, "phone"), transaction)
  customer_match = name_match or phone_match
  customer_reason = "kundens telefonnummer matchar" if phone_match else "kundnamn matchar"
  amount_label = f"{js_str(invoice_total)} {js_str(invoice.get('currency'))}"

  if exact_amount and customer_match:
    return {"confidence": CONFIDENCE.EXACT_AMOUNT_CUSTOMER, "matchReason": f"Exakt belopp ({amount_label}) och {customer_reason}"}
  if exact_amount:
    return {"confidence": CONFIDENCE.EXACT_AMOUNT_ONLY, "matchReason": f"Exakt belopp ({amount_label})"}
  if fuzzy_amount and customer_match:
    return {"confidence": CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, "matchReason": f"Belopp nära (±1%) och {customer_reason}"}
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


_CANDIDATES_SQL = text(f"""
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
     AND {EXCLUDE_CREDIT_NOTES_SQL}
     AND i.status = ANY(:statuses)
   ORDER BY i.id
""")

_PAID_SQL = text("""
  SELECT id, invoice_id FROM invoice_payments
   WHERE company_id = CAST(:c AS uuid) AND invoice_id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL
   ORDER BY id
""")


async def load_invoice_match_pool(session: AsyncSession, company_id: Any) -> InvoiceMatchPool:
  """loadInvoiceMatchPool: the open, payable customer invoices of a company, read once for a whole batch of bank rows. A
  failed invoice read yields an empty pool (no match, never a failed import); a failed payment-voucher read raises,
  because without it a status-leaked paid invoice would be offered again."""
  # Proformas, delivery notes and quotes are never receivables. One SELECT ordered by id, as the pages were.
  try:
    async with session.begin_nested():
      rows = await session.execute(_CANDIDATES_SQL, {"c": str(company_id), "statuses": list(MATCHABLE_INVOICE_STATUSES)})
      invoices = [pg_row(r) for r in rows.mappings().all()]
  except DBAPIError:
    return {"invoices": []}

  payable_invoices = [invoice for invoice in invoices if invoice_document_refusal(invoice) is None]
  # A sent/overdue invoice whose payment voucher exists although the status leaked would double-book the receipt.
  # Partially paid invoices can legitimately take more payments.
  full_candidate_ids = [str(inv["id"]) for inv in payable_invoices if inv.get("status") in ("sent", "overdue")]
  paid_ids: set[str] = set()
  if full_candidate_ids:
    # A refused read raises, as fetchAllRows threw; the savepoint keeps the caller's transaction usable.
    async with session.begin_nested():
      paid = (await session.execute(_PAID_SQL, {"c": str(company_id), "ids": full_candidate_ids})).all()
    paid_ids = {str(row.invoice_id) for row in paid}
  return {"invoices": [inv for inv in payable_invoices if str(inv["id"]) not in paid_ids]}


def match_invoice_candidates(transaction: Mapping[str, Any], pool: InvoiceMatchPool) -> InvoiceMatchResult:
  """matchInvoiceCandidates: one bank row scored against a loaded pool, sorted by confidence (ties prefer the invoice
  asking to be paid to the account the money landed on), plus the foreign-currency invoices withheld for a missing SEK
  conversion. Pure; only income rows match."""
  filtered_invoices = pool["invoices"]
  if _amount(transaction.get("amount")) <= 0 or not filtered_invoices:
    return _empty_result()

  matches: list[InvoiceMatch] = []
  unconverted_fx_invoices: list[InvoiceMatchExclusion] = []

  # OCR/Bankgiro reference: highest confidence, short-circuits. Which invoices a reference names is ocr_keys' one rule.
  normalized_ref = normalize_ocr_reference(transaction.get("reference"))
  if normalized_ref:
    for invoice in invoices_named_by_reference(filtered_invoices, normalized_ref):
      matches.append(
        {
          "invoice": invoice,
          "confidence": CONFIDENCE.OCR_REFERENCE_MATCH,
          "matchReason": f"OCR-referens matchar fakturanummer {js_str(invoice.get('invoice_number'))}",
        }
      )
    if matches:
      return {"matches": matches, "unconvertedFxCount": 0, "unconvertedFxInvoices": []}

  # Fallback: the reference inside the free bank text. Weaker, never short-circuits. It must stand in the text as a whole
  # number ("Inbetalning 2026-10-11" is a date, not invoice 1011), each field searched on its own. The invoice number as
  # written is a needle too ("2026-001"), only when its bare digits are distinctive themselves: otherwise "701" would slip
  # under the floor its 4-digit OCR clears.
  reference_haystacks = [value for value in (transaction.get("description"), transaction.get("merchant_name")) if value]

  def mentioned_in_text(invoice: dict[str, Any], forms: Sequence[InvoiceReferenceForm]) -> bool:
    number = invoice.get("invoice_number")
    needles = distinctive_reference_keys(number, forms)
    if number and normalize_ocr_reference(number) in needles:
      needles.append(number)
    return any(description_mentions_reference(haystack, needle) for needle in needles for haystack in reference_haystacks)

  reference_in_text_ids = {str(invoice["id"]) for invoice in invoices_named_in_tiers(filtered_invoices, mentioned_in_text)} if reference_haystacks else set()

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


def best_invoice_match(transaction: Mapping[str, Any], pool: InvoiceMatchPool, min_confidence: float = 0.80) -> InvoiceMatch | None:
  """bestInvoiceMatch: the highest-confidence match for one bank row when it reaches `min_confidence`, else None. It has
  nowhere to carry why an invoice was withheld: a caller that can show it reads match_invoice_candidates()."""
  matches = match_invoice_candidates(transaction, pool)["matches"]
  if matches and matches[0]["confidence"] >= min_confidence:
    return matches[0]
  return None
